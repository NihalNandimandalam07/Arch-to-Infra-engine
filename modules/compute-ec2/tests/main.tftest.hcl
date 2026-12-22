# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {
  mock_data "aws_ssm_parameter" {
    defaults = { insecure_value = "ami-0123456789abcdef0" }
  }
  mock_data "aws_ami" {
    defaults = { root_device_name = "/dev/xvda", architecture = "arm64" }
  }
}

# A Session Manager jump host, as the Assembly tool would pass it.
variables {
  instance = {
    name           = "shop-dev-bastion-ec2"
    ir_resource_id = "ec2_bastion"
    instance_type  = "t4g.micro"
    os             = "amazon-linux-2023"
  }

  subnet_ids            = ["subnet-0a1b2c3d4e5f60003"]
  security_group_ids    = ["sg-0a1b2c3d4e5f60004"]
  instance_profile_name = "shop-dev-bastion-role"
  kms_key_arn           = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"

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

run "bastion" {
  command = plan

  assert {
    condition     = data.aws_ssm_parameter.ami[0].name == "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
    error_message = "Graviton gets the arm64 Amazon Linux 2023 image."
  }
  assert {
    condition = (
      length(aws_instance.this) == 1 &&
      aws_instance.this[0].tags["Name"] == "shop-dev-bastion-ec2" &&
      aws_instance.this[0].tags["A2IResourceId"] == "ec2_bastion" &&
      aws_instance.this[0].tags["CostCenter"] == "1234"
    )
    error_message = "One server, named and tagged."
  }
  assert {
    condition = (
      one(aws_instance.this[0].metadata_options).http_tokens == "required" &&
      one(aws_instance.this[0].metadata_options).http_put_response_hop_limit == 1 &&
      aws_instance.this[0].associate_public_ip_address == false
    )
    error_message = "IMDSv2 only, one hop, no public IP."
  }
  assert {
    condition = (
      one(aws_instance.this[0].root_block_device).encrypted &&
      one(aws_instance.this[0].root_block_device).kms_key_id == var.kms_key_arn &&
      one(aws_instance.this[0].root_block_device).volume_type == "gp3" &&
      one(aws_instance.this[0].root_block_device).volume_size == 20 &&
      one(aws_instance.this[0].root_block_device).tags["Name"] == "shop-dev-bastion-ec2"
    )
    error_message = "An encrypted, tagged 20 GB gp3 root volume."
  }
  assert {
    condition = (
      aws_instance.this[0].iam_instance_profile == "shop-dev-bastion-role" &&
      aws_instance.this[0].monitoring && aws_instance.this[0].ebs_optimized &&
      aws_instance.this[0].disable_api_termination == false &&
      length(aws_lb_target_group_attachment.this) == 0
    )
    error_message = "Instance profile, monitoring, no termination protection or load balancer by default."
  }
}

run "several_web_servers_behind_a_load_balancer" {
  command = plan

  variables {
    instance = {
      name                   = "shop-dev-web-ec2"
      ir_resource_id         = "ec2_web"
      instance_type          = "t3.small"
      os                     = "ubuntu"
      count                  = 3
      termination_protection = true
    }
    subnet_ids = ["subnet-0a1b2c3d4e5f60003", "subnet-0a1b2c3d4e5f60004"]
    target_group_arns = [
      "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/shop-dev-web-tg/0123456789abcdef",
      "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/shop-dev-api-tg/0123456789abcdef",
    ]
  }

  override_data {
    target = data.aws_ami.this
    values = { root_device_name = "/dev/sda1", architecture = "x86_64" }
  }

  assert {
    condition     = [for i in aws_instance.this : i.tags["Name"]] == ["shop-dev-web-1-ec2", "shop-dev-web-2-ec2", "shop-dev-web-3-ec2"]
    error_message = "Several servers are numbered before the type code."
  }
  assert {
    condition = [for i in aws_instance.this : i.subnet_id] == [
      "subnet-0a1b2c3d4e5f60003", "subnet-0a1b2c3d4e5f60004", "subnet-0a1b2c3d4e5f60003",
    ]
    error_message = "Servers take the subnets in turn."
  }
  assert {
    condition     = length(aws_lb_target_group_attachment.this) == 6
    error_message = "Every server is registered with every target group."
  }
  assert {
    condition     = alltrue([for i in aws_instance.this : i.disable_api_termination])
    error_message = "Termination protection when asked."
  }
  assert {
    condition     = data.aws_ssm_parameter.ami[0].name == "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
    error_message = "Ubuntu 24.04 amd64."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_name_outside_convention" {
  command = plan
  variables {
    instance = { name = "bastion-host", ir_resource_id = "ec2_bastion", instance_type = "t4g.micro", os = "amazon-linux-2023" }
  }
  expect_failures = [var.instance]
}

run "rejects_too_many_servers" {
  command = plan
  variables {
    instance = { name = "shop-dev-web-ec2", ir_resource_id = "ec2_web", instance_type = "t3.small", os = "amazon-linux-2023", count = 51 }
  }
  expect_failures = [var.instance]
}

run "rejects_unknown_os" {
  command = plan
  variables {
    instance = { name = "shop-dev-bastion-ec2", ir_resource_id = "ec2_bastion", instance_type = "t4g.micro", os = "unknown" }
  }
  expect_failures = [var.instance]
}

run "rejects_windows_on_graviton" {
  command = plan
  variables {
    instance = { name = "shop-dev-bastion-ec2", ir_resource_id = "ec2_bastion", instance_type = "t4g.micro", os = "windows" }
  }
  expect_failures = [var.instance]
}

run "rejects_image_for_another_architecture" {
  command = plan
  variables {
    instance = { name = "shop-dev-bastion-ec2", ir_resource_id = "ec2_bastion", instance_type = "t3.micro", os = "amazon-linux-2023", ami_id = "ami-0fedcba9876543210" }
  }
  expect_failures = [aws_instance.this]
}

run "rejects_key_alias" {
  command = plan
  variables {
    kms_key_arn = "alias/shop-dev-data"
  }
  expect_failures = [var.kms_key_arn]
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
      Name        = "x"
    }
  }
  expect_failures = [var.tags]
}
