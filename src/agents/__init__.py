"""The engine's agents (DESIGN.md §8), built on Strands with Claude on Bedrock.

The foundation (step 5a):
- settings.py   which model, effort and limits each agent uses (env overrides)
- model.py      the Strands AnthropicModel on AsyncAnthropicBedrockMantle (same route as extraction)
- tools.py      make_tool (schema-checked, counted tools), SubmitTool (the output contract),
                data_block (diagram text as delimited data)
- base.py       run_agent: one agent until an accepted answer; AgentRun / AgentError; record_run
- artifacts.py  the job's artifacts (local folder now, S3 in step 6) and read/write tools
- testing.py    ScriptedModel: a stand-in for Claude in tests (no AWS, no cost)

The four agents and the orchestrator are built on these in steps 5b-5d.
"""
