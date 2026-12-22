# Approved module: compute-asg. An Auto Scaling group of private servers from a hardened launch
# template: IMDSv2 only, encrypted volumes, no public IPs, an instance profile, registered with
# load balancer target groups and replaced gradually when the template changes. See README.md.

locals {
  asg = var.autoscaling_group

  # Graviton families (t4g, m7g, c7gn, r8g, a1, ...) run arm64 images.
  arch = can(regex("^([a-z]+[0-9]+g[a-z]*|a1)\\.", var.instance.instance_type)) ? "arm64" : "x86_64"

  # Latest AWS-published images, from public SSM parameters.
  ami_parameter = {
    "amazon-linux-2023" = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-${local.arch}"
    "ubuntu"            = "/aws/service/canonical/ubuntu/server/24.04/stable/current/${local.arch == "arm64" ? "arm64" : "amd64"}/hvm/ebs-gp3/ami-id"
    "windows"           = "/aws/service/ami-windows-latest/Windows_Server-2022-English-Full-Base"
  }[var.instance.os]

  ami_id = var.instance.ami_id != null ? var.instance.ami_id : data.aws_ssm_parameter.ami[0].insecure_value

  root_volume_size_gb = coalesce(var.instance.root_volume_size_gb, var.instance.os == "windows" ? 50 : 20)

  # Health from the load balancer when there is one: a server that stops answering is replaced.
  health_check_type = length(var.target_group_arns) > 0 ? "ELB" : "EC2"

  asg_tags = merge(var.tags, { Name = local.asg.name, A2IResourceId = local.asg.ir_resource_id })
}

data "aws_ssm_parameter" "ami" {
  count = var.instance.ami_id == null ? 1 : 0

  name = local.ami_parameter
}

# The image's root device name differs per OS (/dev/xvda, /dev/sda1).
data "aws_ami" "this" {
  filter {
    name   = "image-id"
    values = [local.ami_id]
  }
}

# ---- Launch template -------------------------------------------------------------------------

resource "aws_launch_template" "this" {
  name                   = local.asg.launch_template_name
  description            = "Servers of ${local.asg.name}"
  image_id               = local.ami_id
  instance_type          = var.instance.instance_type
  update_default_version = true
  user_data              = var.instance.user_data == null ? null : base64encode(var.instance.user_data)

  iam_instance_profile {
    name = var.instance_profile_name
  }

  # IMDSv2 only: credentials from the metadata service need a session token, which blocks the
  # common SSRF path to them. One hop, so containers on the host can't reach it either.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "disabled"
  }

  # Private addresses only; traffic comes in through the load balancer and leaves through NAT.
  network_interfaces {
    device_index                = 0
    associate_public_ip_address = false
    security_groups             = var.security_group_ids
    delete_on_termination       = true
  }

  block_device_mappings {
    device_name = data.aws_ami.this.root_device_name

    ebs {
      volume_type           = "gp3"
      volume_size           = local.root_volume_size_gb
      encrypted             = true
      kms_key_id            = var.kms_key_arn
      delete_on_termination = true
    }
  }

  monitoring {
    enabled = true
  }

  dynamic "tag_specifications" {
    for_each = ["instance", "volume", "network-interface"]

    content {
      resource_type = tag_specifications.value
      tags          = local.asg_tags
    }
  }

  tags = merge(var.tags, { Name = local.asg.launch_template_name, A2IResourceId = local.asg.ir_resource_id })

  lifecycle {
    precondition {
      condition     = data.aws_ami.this.architecture == local.arch
      error_message = "instance.ami_id is built for a different architecture than instance.instance_type."
    }
  }
}

# ---- Auto Scaling group ----------------------------------------------------------------------

resource "aws_autoscaling_group" "this" {
  name                = local.asg.name
  vpc_zone_identifier = var.subnet_ids
  min_size            = local.asg.min_size
  max_size            = local.asg.max_size
  desired_capacity    = local.asg.desired_capacity

  launch_template {
    id      = aws_launch_template.this.id
    version = aws_launch_template.this.latest_version
  }

  target_group_arns         = var.target_group_arns
  health_check_type         = local.health_check_type
  health_check_grace_period = local.asg.health_check_grace_period
  default_instance_warmup   = local.asg.health_check_grace_period

  # A new template version (a new image, new settings) replaces servers a few at a time, keeping
  # at least 90% of capacity in service.
  instance_refresh {
    strategy = "Rolling"

    preferences {
      min_healthy_percentage = 90
    }
  }

  enabled_metrics = [
    "GroupDesiredCapacity", "GroupInServiceInstances", "GroupMaxSize", "GroupMinSize",
    "GroupPendingInstances", "GroupTerminatingInstances", "GroupTotalInstances",
  ]

  dynamic "tag" {
    for_each = local.asg_tags

    content {
      key   = tag.key
      value = tag.value
      # The launch template tags the servers and volumes.
      propagate_at_launch = false
    }
  }

  lifecycle {
    # The scaling policy moves desired_capacity; Terraform shouldn't move it back.
    ignore_changes = [desired_capacity]
  }
}

resource "aws_autoscaling_policy" "cpu" {
  count = local.asg.cpu_scaling ? 1 : 0

  name                   = "cpu-target-${local.asg.cpu_target_percent}"
  autoscaling_group_name = aws_autoscaling_group.this.name
  policy_type            = "TargetTrackingScaling"

  target_tracking_configuration {
    predefined_metric_specification {
      predefined_metric_type = "ASGAverageCPUUtilization"
    }
    target_value = local.asg.cpu_target_percent
  }
}
