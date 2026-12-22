# Offline tests: `terraform test` from the module directory. The AWS provider is mocked, so no
# credentials are needed and nothing is created.

mock_provider "aws" {
  mock_data "aws_ssm_parameter" {
    defaults = { insecure_value = "ami-0123456789abcdef0" }
  }
  mock_data "aws_ami" {
    defaults = { root_device_name = "/dev/xvda", architecture = "x86_64" }
  }
}

# asg_app of src/ir/examples/three_tier_web.json, as the Assembly tool would pass it.
variables {
  autoscaling_group = {
    name                 = "shop-dev-app-asg"
    launch_template_name = "shop-dev-app-lt"
    ir_resource_id       = "asg_app"
    min_size             = 2
    max_size             = 4
    desired_capacity     = 2
  }

  instance = { instance_type = "t3.medium", os = "amazon-linux-2023" }

  subnet_ids            = ["subnet-0a1b2c3d4e5f60003", "subnet-0a1b2c3d4e5f60004"]
  security_group_ids    = ["sg-0a1b2c3d4e5f60002"]
  instance_profile_name = "shop-dev-app-role"
  kms_key_arn           = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
  target_group_arns     = ["arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/shop-dev-app-tg/0123456789abcdef"]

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

run "app_servers" {
  command = plan

  assert {
    condition     = data.aws_ssm_parameter.ami[0].name == "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
    error_message = "The latest Amazon Linux 2023 x86_64 image."
  }
  assert {
    condition = (
      one(aws_launch_template.this.metadata_options).http_tokens == "required" &&
      one(aws_launch_template.this.metadata_options).http_put_response_hop_limit == 1 &&
      one(aws_launch_template.this.metadata_options).http_endpoint == "enabled"
    )
    error_message = "IMDSv2 only, one hop."
  }
  assert {
    condition = (
      one(aws_launch_template.this.network_interfaces).associate_public_ip_address == "false" &&
      one(aws_launch_template.this.network_interfaces).security_groups == toset(["sg-0a1b2c3d4e5f60002"])
    )
    error_message = "No public IP; the given security group."
  }
  assert {
    condition = (
      one(aws_launch_template.this.block_device_mappings).device_name == "/dev/xvda" &&
      one(one(aws_launch_template.this.block_device_mappings).ebs).encrypted == "true" &&
      one(one(aws_launch_template.this.block_device_mappings).ebs).kms_key_id == var.kms_key_arn &&
      one(one(aws_launch_template.this.block_device_mappings).ebs).volume_type == "gp3" &&
      one(one(aws_launch_template.this.block_device_mappings).ebs).volume_size == 20
    )
    error_message = "A 20 GB gp3 root volume encrypted with the given key."
  }
  assert {
    condition     = one(aws_launch_template.this.iam_instance_profile).name == "shop-dev-app-role" && one(aws_launch_template.this.monitoring).enabled
    error_message = "The instance profile, and detailed monitoring."
  }
  assert {
    condition     = toset([for t in aws_launch_template.this.tag_specifications : t.resource_type]) == toset(["instance", "volume", "network-interface"])
    error_message = "Servers, volumes and network interfaces are tagged."
  }
  assert {
    condition = (
      aws_autoscaling_group.this.min_size == 2 && aws_autoscaling_group.this.max_size == 4 &&
      aws_autoscaling_group.this.health_check_type == "ELB" &&
      aws_autoscaling_group.this.target_group_arns == toset(var.target_group_arns) &&
      aws_autoscaling_group.this.vpc_zone_identifier == toset(var.subnet_ids)
    )
    error_message = "2 to 4 servers in the app subnets, registered with the target group and health-checked by it."
  }
  assert {
    condition     = one(aws_autoscaling_group.this.instance_refresh).strategy == "Rolling" && one(one(aws_autoscaling_group.this.instance_refresh).preferences).min_healthy_percentage == 90
    error_message = "Template changes replace servers gradually."
  }
  assert {
    condition     = length(aws_autoscaling_policy.cpu) == 1 && one(aws_autoscaling_policy.cpu[0].target_tracking_configuration).target_value == 60
    error_message = "Target tracking on 60% CPU by default."
  }
  assert {
    condition = alltrue([
      for t in aws_autoscaling_group.this.tag : t.propagate_at_launch == false
    ]) && contains([for t in aws_autoscaling_group.this.tag : "${t.key}=${t.value}"], "Name=shop-dev-app-asg")
    error_message = "The group carries the tags; the launch template tags the servers."
  }
}

run "graviton_ubuntu_with_pinned_size" {
  command = plan

  variables {
    instance = { instance_type = "m7g.large", os = "ubuntu", root_volume_size_gb = 40 }
  }

  override_data {
    target = data.aws_ami.this
    values = { root_device_name = "/dev/sda1", architecture = "arm64" }
  }

  assert {
    condition     = data.aws_ssm_parameter.ami[0].name == "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
    error_message = "Graviton gets the arm64 Ubuntu 24.04 image."
  }
  assert {
    condition     = one(aws_launch_template.this.block_device_mappings).device_name == "/dev/sda1" && one(one(aws_launch_template.this.block_device_mappings).ebs).volume_size == 40
    error_message = "Root device from the image; size from the input."
  }
}

run "pinned_image_without_load_balancer" {
  command = plan

  variables {
    instance          = { instance_type = "t3.small", os = "amazon-linux-2023", ami_id = "ami-0fedcba9876543210" }
    target_group_arns = []
    autoscaling_group = {
      name                 = "shop-dev-worker-asg"
      launch_template_name = "shop-dev-worker-lt"
      ir_resource_id       = "asg_worker"
      min_size             = 1
      max_size             = 1
      cpu_scaling          = false
    }
  }

  assert {
    condition     = length(data.aws_ssm_parameter.ami) == 0 && aws_launch_template.this.image_id == "ami-0fedcba9876543210"
    error_message = "A pinned image skips the lookup."
  }
  assert {
    condition     = aws_autoscaling_group.this.health_check_type == "EC2" && length(aws_autoscaling_policy.cpu) == 0
    error_message = "EC2 health checks without a load balancer; no scaling policy when switched off."
  }
}

# ---- what is refused -----------------------------------------------------------------------

run "rejects_sizes_out_of_order" {
  command = plan
  variables {
    autoscaling_group = { name = "shop-dev-app-asg", launch_template_name = "shop-dev-app-lt", ir_resource_id = "asg_app", min_size = 3, max_size = 2 }
  }
  expect_failures = [var.autoscaling_group]
}

run "rejects_desired_above_max" {
  command = plan
  variables {
    autoscaling_group = { name = "shop-dev-app-asg", launch_template_name = "shop-dev-app-lt", ir_resource_id = "asg_app", min_size = 1, max_size = 2, desired_capacity = 5 }
  }
  expect_failures = [var.autoscaling_group]
}

run "rejects_names_outside_convention" {
  command = plan
  variables {
    autoscaling_group = { name = "shop-dev-app-asg", launch_template_name = "shop-dev-app-template", ir_resource_id = "asg_app", min_size = 1, max_size = 2 }
  }
  expect_failures = [var.autoscaling_group]
}

run "rejects_unknown_os" {
  command = plan
  variables {
    instance = { instance_type = "t3.medium", os = "unknown" }
  }
  expect_failures = [var.instance]
}

run "rejects_windows_on_graviton" {
  command = plan
  variables {
    instance = { instance_type = "t4g.medium", os = "windows" }
  }
  expect_failures = [var.instance]
}

run "rejects_image_for_another_architecture" {
  command = plan
  variables {
    instance = { instance_type = "t4g.medium", os = "amazon-linux-2023", ami_id = "ami-0fedcba9876543210" }
  }
  expect_failures = [aws_launch_template.this]
}

run "rejects_tiny_root_volume" {
  command = plan
  variables {
    instance = { instance_type = "t3.medium", os = "amazon-linux-2023", root_volume_size_gb = 4 }
  }
  expect_failures = [var.instance]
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
