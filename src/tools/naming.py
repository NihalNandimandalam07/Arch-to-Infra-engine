"""Resource names and mandatory tags from config/naming.yaml (DESIGN.md §16).

The Assembly tool calls this for every generated resource; approved modules re-check the result
with their own input validation. Names depend only on the IR (ids, deployment) and the config,
so the same IR always gives the same names and re-runs never rename resources.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "naming.yaml"

# Parts of a standard name: lowercase alphanumerics separated by single hyphens.
_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


class NamingError(ValueError):
    """The inputs can't produce a name that follows the convention."""


@dataclass(frozen=True)
class Naming:
    config: dict[str, Any]

    # ---- parts -------------------------------------------------------------------------------

    def code(self, ir_type: str) -> str:
        return self._type(ir_type)["code"]

    def component(self, ir_type: str, ir_id: str) -> str:
        """The IR id without the type's words: vpc_main -> main, igw -> ''."""
        strip = set(self._type(ir_type)["strip"])
        words = [w for w in ir_id.split("_") if w and w not in strip]
        return "-".join(words)

    # ---- names -------------------------------------------------------------------------------

    def name(
        self,
        ir_type: str,
        ir_id: str,
        *,
        prefix: str,
        env: str,
        account_id: str | None = None,
        region: str | None = None,
        component: str | None = None,
    ) -> str:
        """The AWS name for one resource.

        `component` overrides the one derived from `ir_id`; the Assembly tool uses it for
        resources the IR implies but doesn't list (a subnet's route table, an app's role).
        """
        self._check_prefix_env(prefix, env)
        comp = self.component(ir_type, ir_id) if component is None else component
        if comp and not _NAME_RE.match(comp):
            raise NamingError(f"component {comp!r} must be lowercase words joined by hyphens")
        code = self.code(ir_type)
        exception = self.config.get("exceptions", {}).get(ir_type, {})
        pattern = exception.get("pattern", self.config["pattern"])
        values = {
            "prefix": prefix,
            "env": env,
            "type": code,
            "account_id": account_id,
            "region": region,
        }
        for needed in ("account_id", "region"):
            if "{" + needed + "}" in pattern and not values[needed]:
                raise NamingError(f"{ir_type} names need {needed}")

        full = _render(pattern, values, comp)
        limit = self._limit(code)
        if len(full) <= limit:
            return full

        # Too long: shorten the component and append a hash of the full name, so two long
        # components that share a beginning still get different names.
        suffix = "-" + hashlib.sha256(full.encode()).hexdigest()[: self.config["hash_length"]]
        room = limit - (len(_render(pattern, values, "x")) - 1) - len(suffix)
        if not comp or room < 1:
            raise NamingError(f"{full!r} is longer than {limit} characters and can't be shortened")
        short = comp[:room].rstrip("-") + suffix
        return _render(pattern, values, short)

    def check_name(self, ir_type: str, name: str) -> list[str]:
        """Problems with a name a module or plan carries (empty list = follows the convention)."""
        code = self.code(ir_type)
        problems = []
        if len(name) > self._limit(code):
            problems.append(f"longer than {self._limit(code)} characters")
        exception = self.config.get("exceptions", {}).get(ir_type, {})
        if "pattern" not in exception and not (
            _NAME_RE.match(name) and (name.endswith("-" + code) or name == code)
        ):
            problems.append(f"must be lowercase words joined by hyphens, ending in '-{code}'")
        return problems

    # ---- tags --------------------------------------------------------------------------------

    def tags(
        self,
        *,
        name: str,
        deployment: dict[str, Any],
        job_id: str,
        resource_id: str,
    ) -> dict[str, str]:
        """Mandatory tags plus the deployment's extra tags (which can't override them)."""
        extra = dict(deployment.get("tags", {}))
        values = {
            "name": name,
            "prefix": deployment["name_prefix"],
            "env": deployment["environment"],
            "owner": deployment["owner"],
            "cost_center": extra.get("CostCenter", ""),
            "job_id": job_id,
            "resource_id": resource_id,
        }
        mandatory = {k: str(v).format(**values) for k, v in self.config["mandatory_tags"].items()}
        missing = sorted(k for k, v in mandatory.items() if not v)
        if missing:
            raise NamingError(f"mandatory tags without a value: {', '.join(missing)}")
        reserved = sorted(k for k in extra if k in mandatory and k != "CostCenter")
        reserved += sorted(k for k in extra if k.startswith("aws:"))
        if reserved:
            raise NamingError(f"deployment.tags may not set: {', '.join(reserved)}")
        return {**extra, **mandatory}

    # ---- helpers -----------------------------------------------------------------------------

    def _type(self, ir_type: str) -> dict[str, Any]:
        try:
            return self.config["types"][ir_type]
        except KeyError:
            raise NamingError(f"no naming rule for IR type {ir_type!r}") from None

    def _limit(self, code: str) -> int:
        limits = self.config["max_length"]
        return int(limits.get(code, limits["default"]))

    def _check_prefix_env(self, prefix: str, env: str) -> None:
        rule = self.config["prefix"]
        if not (rule["min_length"] <= len(prefix) <= rule["max_length"]) or not re.match(
            rule["regex"], prefix
        ):
            raise NamingError(f"prefix {prefix!r} doesn't follow the naming rule")
        if env not in self.config["environments"]:
            raise NamingError(f"environment {env!r} must be one of {self.config['environments']}")


def _render(pattern: str, values: dict[str, Any], component: str) -> str:
    """Fill the pattern; an empty component disappears together with one separator."""
    if not component:
        pattern = re.sub(r"[-/]?\{component\}", "", pattern, count=1)
        if pattern.startswith("{component}"):
            pattern = pattern.removeprefix("{component}").lstrip("-/")
    return pattern.format(**values, component=component)


@lru_cache(maxsize=4)
def load(path: str | Path = CONFIG_PATH) -> Naming:
    with open(path, encoding="utf-8") as f:
        return Naming(yaml.safe_load(f))
