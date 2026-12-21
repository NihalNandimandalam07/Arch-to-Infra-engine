# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {}

# The security groups of src/ir/examples/three_tier_web.json, inferred from its links, as the
# Assembly tool would pass them.
variables {
  vpc_id = "vpc-0a1b2c3d4e5f60001"

  security_groups = {
    sg_alb = {
      name            = "shop-dev-alb-sg"
      description     = "Web load balancer: HTTPS from the internet, HTTP only to redirect"
      ir_resource_id  = "sg_alb"
      internet_facing = true
      ingress = [
        { port = 443, from_cidr = "0.0.0.0/0", derived_from_link = "l_users_alb" },
        { port = 80, from_cidr = "0.0.0.0/0", description = "HTTP from the internet, redirected to HTTPS" },
      ]
      egress = [{ port = 8080, to_group = "sg_app", derived_from_link = "l_alb_app" }]
    }
    sg_app = {
      name           = "shop-dev-app-sg"
      description    = "App servers: traffic from the load balancer only"
      ir_resource_id = "sg_app"
      ingress        = [{ port = 8080, from_group = "sg_alb", derived_from_link = "l_alb_app" }]
      egress = [
        { port = 5432, to_group = "sg_db", derived_from_link = "l_app_db" },
        { port = 443, to_cidr = "0.0.0.0/0", description = "HTTPS to AWS APIs (S3) and updates through NAT" },
      ]
    }
    sg_db = {
      name           = "shop-dev-db-sg"
      description    = "PostgreSQL: connections from the app servers only"
      ir_resource_id = "sg_db"
      ingress        = [{ port = 5432, from_group = "sg_app", derived_from_link = "l_app_db" }]
    }
  }

  tags = {
    Application = "shop"
    Environment = "dev"
    Owner       = "platform-team"
    CostCenter  = "1234"
    ManagedBy   = "terraform"
    GeneratedBy = "arch-to-infra-engine"
    A2IJobId    = "job123"
  }
}

# ---- what gets built -----------------------------------------------------------------------

run "three_tier_groups" {
  command = plan

  assert {
    condition     = length(aws_security_group.this) == 3 && length(aws_vpc_security_group_ingress_rule.this) == 4 && length(aws_vpc_security_group_egress_rule.this) == 3
    error_message = "Expected 3 groups, 4 ingress rules and 3 egress rules."
  }
  assert {
    condition = toset(keys(aws_vpc_security_group_ingress_rule.this)) == toset([
      "sg_alb/tcp/443/0.0.0.0/0", "sg_alb/tcp/80/0.0.0.0/0", "sg_app/tcp/8080/sg_alb", "sg_db/tcp/5432/sg_app",
    ])
    error_message = "Rule keys are built from what each rule allows."
  }
  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.this["sg_db/tcp/5432/sg_app"].from_port == 5432 &&
      aws_vpc_security_group_ingress_rule.this["sg_db/tcp/5432/sg_app"].to_port == 5432 &&
      aws_vpc_security_group_ingress_rule.this["sg_db/tcp/5432/sg_app"].ip_protocol == "tcp" &&
      aws_vpc_security_group_ingress_rule.this["sg_db/tcp/5432/sg_app"].cidr_ipv4 == null
    )
    error_message = "The database accepts tcp 5432 from a group, not from an address range."
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.this["sg_db/tcp/5432/sg_app"].description == "TCP 5432 from shop-dev-app-sg"
    error_message = "A rule without a description gets one naming the port and peer."
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.this["sg_alb/tcp/80/0.0.0.0/0"].description == "HTTP from the internet, redirected to HTTPS"
    error_message = "A given description is kept."
  }
  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.this["sg_app/tcp/8080/sg_alb"].tags["A2ILinkId"] == "l_alb_app" &&
      aws_vpc_security_group_ingress_rule.this["sg_app/tcp/8080/sg_alb"].tags["A2IResourceId"] == "sg_app" &&
      !contains(keys(aws_vpc_security_group_ingress_rule.this["sg_alb/tcp/80/0.0.0.0/0"].tags), "A2ILinkId")
    )
    error_message = "Rules derived from a link carry its id; others don't."
  }
  assert {
    condition = (
      aws_security_group.this["sg_app"].name == "shop-dev-app-sg" &&
      aws_security_group.this["sg_app"].vpc_id == "vpc-0a1b2c3d4e5f60001" &&
      aws_security_group.this["sg_app"].revoke_rules_on_delete &&
      aws_security_group.this["sg_app"].tags["Name"] == "shop-dev-app-sg" &&
      aws_security_group.this["sg_app"].tags["CostCenter"] == "1234"
    )
    error_message = "Groups carry their name, VPC and the mandatory tags."
  }
}

run "group_without_rules" {
  command = plan

  variables {
    security_groups = {
      sg_bastion = { name = "shop-dev-bastion-sg", description = "Bastion: no access until rules are added", ir_resource_id = "sg_bastion" }
    }
  }

  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.this) == 0 && length(aws_vpc_security_group_egress_rule.this) == 0
    error_message = "A group with no rules allows nothing."
  }
}

run "prefix_list_and_udp" {
  command = plan

  variables {
    security_groups = {
      sg_app = {
        name           = "shop-dev-app-sg"
        description    = "App servers"
        ir_resource_id = "sg_app"
        egress = [
          { port = 443, to_prefix_list = "pl-63a5400a", description = "HTTPS to S3 through the gateway endpoint" },
          { port = 53, protocol = "udp", to_cidr = "10.0.0.2/32", description = "DNS to the VPC resolver" },
        ]
      }
    }
  }

  assert {
    condition = (
      aws_vpc_security_group_egress_rule.this["sg_app/tcp/443/pl-63a5400a"].prefix_list_id == "pl-63a5400a" &&
      aws_vpc_security_group_egress_rule.this["sg_app/udp/53/10.0.0.2/32"].ip_protocol == "udp"
    )
    error_message = "Prefix list and UDP rules."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_internet_ingress_on_ssh" {
  command = plan
  variables {
    security_groups = {
      sg_app = { name = "shop-dev-app-sg", description = "App", ir_resource_id = "sg_app", ingress = [{ port = 22, from_cidr = "0.0.0.0/0" }] }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_internet_ingress_without_internet_facing" {
  command = plan
  variables {
    security_groups = {
      sg_app = { name = "shop-dev-app-sg", description = "App", ir_resource_id = "sg_app", ingress = [{ port = 443, from_cidr = "0.0.0.0/0" }] }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_internet_facing_on_other_ports" {
  command = plan
  variables {
    security_groups = {
      sg_alb = { name = "shop-dev-alb-sg", description = "LB", ir_resource_id = "sg_alb", internet_facing = true, ingress = [{ port = 8080, from_cidr = "0.0.0.0/0" }] }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_rule_with_two_sources" {
  command = plan
  variables {
    security_groups = {
      sg_db  = { name = "shop-dev-db-sg", description = "DB", ir_resource_id = "sg_db", ingress = [{ port = 5432, from_group = "sg_app", from_cidr = "10.0.0.0/16" }] }
      sg_app = { name = "shop-dev-app-sg", description = "App", ir_resource_id = "sg_app" }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_rule_without_a_source" {
  command = plan
  variables {
    security_groups = {
      sg_db = { name = "shop-dev-db-sg", description = "DB", ir_resource_id = "sg_db", ingress = [{ port = 5432 }] }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_unknown_group_reference" {
  command = plan
  variables {
    security_groups = {
      sg_db = { name = "shop-dev-db-sg", description = "DB", ir_resource_id = "sg_db", ingress = [{ port = 5432, from_group = "sg_missing" }] }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_all_protocols" {
  command = plan
  variables {
    security_groups = {
      sg_app = { name = "shop-dev-app-sg", description = "App", ir_resource_id = "sg_app", egress = [{ port = 443, protocol = "-1", to_cidr = "0.0.0.0/0" }] }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_cidr_with_host_bits" {
  command = plan
  variables {
    security_groups = {
      sg_app = { name = "shop-dev-app-sg", description = "App", ir_resource_id = "sg_app", ingress = [{ port = 8080, from_cidr = "10.0.1.5/16" }] }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_duplicate_rule" {
  command = plan
  variables {
    security_groups = {
      sg_app = {
        name = "shop-dev-app-sg", description = "App", ir_resource_id = "sg_app"
        ingress = [
          { port = 8080, from_cidr = "10.0.0.0/16" },
          { port = 8080, from_cidr = "10.0.0.0/16", description = "Again" },
        ]
      }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_reserved_sg_prefix" {
  command = plan
  variables {
    security_groups = {
      sg_app = { name = "sg-dev-app-sg", description = "App", ir_resource_id = "sg_app" }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_name_outside_convention" {
  command = plan
  variables {
    security_groups = {
      sg_app = { name = "shop-dev-app-securitygroup", description = "App", ir_resource_id = "sg_app" }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_description_with_unsupported_characters" {
  command = plan
  variables {
    security_groups = {
      sg_app = { name = "shop-dev-app-sg", description = "App servers <prod> ✓", ir_resource_id = "sg_app" }
    }
  }
  expect_failures = [var.security_groups]
}

run "rejects_reserved_tags" {
  command = plan
  variables {
    tags = {
      Application = "shop"
      Environment = "dev"
      Owner       = "platform-team"
      CostCenter  = "1234"
      ManagedBy   = "terraform"
      GeneratedBy = "arch-to-infra-engine"
      A2IJobId    = "job123"
      A2ILinkId   = "l_x"
    }
  }
  expect_failures = [var.tags]
}
