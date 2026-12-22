# Approved module: compute-ec2. One or more identical private servers with the same hardening as
# compute-asg: IMDSv2 only, encrypted volumes, no public IPs, an instance profile. For servers that
# aren't part of an Auto Scaling group, such as a Session Manager jump host. See README.md.

locals {
  inst = var.instance

  # Graviton families (t4g, m7g, c7gn, r8g, a1, ...) run arm64 images.
  arch = can(regex("^([a-z]+[0-9]+g[a-z]*|a1)\\.", local.inst.instance_type)) ? "arm64" : "x86_64"

  ami_parameter = {
    "amazon-linux-2023" = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-${local.arch}"
    "ubuntu"            = "/aws/service/canonical/ubuntu/server/24.04/stable/current/${local.arch == "arm64" ? "arm64" : "amd64"}/hvm/ebs-gp3/ami-id"
    "windows"           = "/aws/service/ami-windows-latest/Windows_Server-2022-English-Full-Base"
  }[local.inst.os]

  ami_id = local.inst.ami_id != null ? local.inst.ami_id : data.aws_ssm_parameter.ami[0].insecure_value

  root_volume_size_gb = coalesce(local.inst.root_volume_size_gb, local.inst.os == "windows" ? 50 : 20)

  # One server keeps the name as given; several are numbered before the type code.
  names = [
    for i in range(local.inst.count) :
    local.inst.count == 1 ? local.inst.name : "${trimsuffix(local.inst.name, "-ec2")}-${i + 1}-ec2"
  ]

  # Every (target group, server) pair, keyed by position so the keys are known at plan time.
  attachments = {
    for pair in setproduct(range(length(var.target_group_arns)), range(local.inst.count)) :
    "${pair[0]}-${pair[1]}" => { target_group = pair[0], server = pair[1] }
  }
}

data "aws_ssm_parameter" "ami" {
  count = local.inst.ami_id == null ? 1 : 0

  name = local.ami_parameter
}

data "aws_ami" "this" {
  filter {
    name   = "image-id"
    values = [local.ami_id]
  }
}

# ---- Servers ---------------------------------------------------------------------------------

resource "aws_instance" "this" {
  count = local.inst.count

  ami                  = local.ami_id
  instance_type        = local.inst.instance_type
  subnet_id            = var.subnet_ids[count.index % length(var.subnet_ids)]
  iam_instance_profile = var.instance_profile_name
  user_data_base64     = local.inst.user_data == null ? null : base64encode(local.inst.user_data)

  vpc_security_group_ids      = var.security_group_ids
  associate_public_ip_address = false

  ebs_optimized           = true
  monitoring              = true
  disable_api_termination = local.inst.termination_protection

  # IMDSv2 only, one hop (see compute-asg).
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "disabled"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = local.root_volume_size_gb
    encrypted             = true
    kms_key_id            = var.kms_key_arn
    delete_on_termination = true

    tags = merge(var.tags, { Name = local.names[count.index], A2IResourceId = local.inst.ir_resource_id })
  }

  tags = merge(var.tags, { Name = local.names[count.index], A2IResourceId = local.inst.ir_resource_id })

  lifecycle {
    # A single server keeps its disk. When AWS publishes a newer image, Terraform must not destroy
    # and recreate the server; it is patched in place (Session Manager / Patch Manager), or
    # replaced on purpose with `terraform apply -replace`.
    ignore_changes = [ami]

    precondition {
      condition     = data.aws_ami.this.architecture == local.arch
      error_message = "instance.ami_id is built for a different architecture than instance.instance_type."
    }
  }
}

resource "aws_lb_target_group_attachment" "this" {
  for_each = local.attachments

  target_group_arn = var.target_group_arns[each.value.target_group]
  target_id        = aws_instance.this[each.value.server].id
}
