# Terraform Module Knowledge Base (DESIGN.md §10, D10): a Bedrock Knowledge Base over the module
# documents that scripts/publish_modules.py writes to kb/ in the registry bucket. The
# Requirements agent searches it to choose a module by meaning, then reads exact inputs from
# registry/index.json (registry_lookup), never from search results.
#
#   registry bucket kb/*.md ──▶ data source (kb/ only, 300-token chunks)
#        ──▶ Titan Text Embeddings V2 (1024 floats) ──▶ S3 Vectors index "modules"

locals {
  kb_name               = "${var.name_prefix}-module-kb"
  kb_vector_bucket_name = "${var.name_prefix}-kb-vectors-${local.bucket_suffix}"
  kb_index_name         = "modules"
  kb_embedding_model    = "amazon.titan-embed-text-v2:0"
  kb_embedding_arn      = "arn:${data.aws_partition.current.partition}:bedrock:${var.region}::foundation-model/${local.kb_embedding_model}"
  kb_dimensions         = 1024
  kb_docs_prefix        = "kb/"
}

# ---- vector store ------------------------------------------------------------------------------

resource "aws_s3vectors_vector_bucket" "kb" {
  vector_bucket_name = local.kb_vector_bucket_name

  encryption_configuration = [{
    sse_type    = "aws:kms"
    kms_key_arn = aws_kms_key.engine.arn
  }]

  # The vectors are derived from kb/ documents and can be rebuilt by a sync at any time.
  force_destroy = true

  # S3 Vectors background indexing needs the engine key's S3VectorsIndexing statement first.
  depends_on = [aws_kms_key.engine]
}

resource "aws_s3vectors_index" "modules" {
  vector_bucket_name = aws_s3vectors_vector_bucket.kb.vector_bucket_name
  index_name         = local.kb_index_name

  data_type       = "float32" # S3 Vectors supports only floating-point embeddings
  dimension       = local.kb_dimensions
  distance_metric = "cosine"

  # Bedrock stores each chunk's text and its own bookkeeping in these two keys. They are large,
  # so they must be non-filterable: filterable metadata is limited to a small size per vector.
  # Our own metadata (module, version, ir_types) stays filterable.
  metadata_configuration {
    non_filterable_metadata_keys = ["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"]
  }
}

# ---- role the Knowledge Base works as ----------------------------------------------------------

data "aws_iam_policy_document" "kb_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["bedrock.amazonaws.com"]
    }

    # Only Knowledge Bases in this account and Region may use the role (confused deputy).
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:${data.aws_partition.current.partition}:bedrock:${var.region}:${local.account_id}:knowledge-base/*"]
    }
  }
}

resource "aws_iam_role" "kb" {
  name               = "${var.name_prefix}-kb-role"
  description        = "Bedrock Knowledge Base ${local.kb_name}: reads registry kb/ documents, embeds them, stores and queries vectors."
  assume_role_policy = data.aws_iam_policy_document.kb_assume.json
}

data "aws_iam_policy_document" "kb" {
  statement {
    sid       = "EmbedWithTitanV2"
    actions   = ["bedrock:InvokeModel"]
    resources = [local.kb_embedding_arn]
  }

  # Only the kb/ documents in the registry bucket: not the module zips, index or policies.
  statement {
    sid       = "ListRegistryKbDocs"
    actions   = ["s3:ListBucket"]
    resources = [module.registry_bucket.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = [local.kb_docs_prefix, "${local.kb_docs_prefix}*"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceAccount"
      values   = [local.account_id]
    }
  }

  statement {
    sid       = "ReadRegistryKbDocs"
    actions   = ["s3:GetObject"]
    resources = ["${module.registry_bucket.arn}/${local.kb_docs_prefix}*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceAccount"
      values   = [local.account_id]
    }
  }

  # The registry bucket is encrypted with the engine key; reading through S3 needs Decrypt.
  statement {
    sid       = "DecryptRegistryDocsViaS3"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.engine.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.region}.amazonaws.com"]
    }
  }

  statement {
    sid = "ReadWriteModuleVectors"
    actions = [
      "s3vectors:PutVectors",
      "s3vectors:GetVectors",
      "s3vectors:DeleteVectors",
      "s3vectors:QueryVectors",
      "s3vectors:GetIndex",
    ]
    resources = [aws_s3vectors_index.modules.index_arn]
  }

  # The vectors are encrypted with the engine key; using them through S3 Vectors needs it.
  statement {
    sid       = "UseKeyViaS3Vectors"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.engine.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3vectors.${var.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "kb" {
  name   = "module-kb-access"
  role   = aws_iam_role.kb.id
  policy = data.aws_iam_policy_document.kb.json
}

# ---- the Knowledge Base and its data source ----------------------------------------------------

resource "aws_bedrockagent_knowledge_base" "modules" {
  name        = local.kb_name
  description = "Approved Terraform module documents (registry kb/). Used by the Requirements agent to choose modules by meaning."
  role_arn    = aws_iam_role.kb.arn

  knowledge_base_configuration {
    type = "VECTOR"

    vector_knowledge_base_configuration {
      embedding_model_arn = local.kb_embedding_arn

      embedding_model_configuration {
        bedrock_embedding_model_configuration {
          dimensions          = local.kb_dimensions
          embedding_data_type = "FLOAT32"
        }
      }
    }
  }

  storage_configuration {
    type = "S3_VECTORS"

    s3_vectors_configuration {
      index_arn = aws_s3vectors_index.modules.index_arn
    }
  }

  # Bedrock checks the role's access when the Knowledge Base is created.
  depends_on = [aws_iam_role_policy.kb]
}

resource "aws_bedrockagent_data_source" "registry_kb_docs" {
  knowledge_base_id = aws_bedrockagent_knowledge_base.modules.id
  name              = "registry-kb-docs"
  description       = "kb/ in the registry bucket: one document per module (README + example inputs) with .metadata.json."

  # Removing the data source also removes its vectors, so nothing stale stays searchable.
  data_deletion_policy = "DELETE"

  data_source_configuration {
    type = "S3"

    s3_configuration {
      bucket_arn         = module.registry_bucket.arn
      inclusion_prefixes = [local.kb_docs_prefix]
    }
  }

  # READMEs have short sections (inputs, secure defaults, cost); 300 tokens keeps a chunk to
  # about one topic, and 20% overlap keeps sentences that cross a boundary findable.
  vector_ingestion_configuration {
    chunking_configuration {
      chunking_strategy = "FIXED_SIZE"

      fixed_size_chunking_configuration {
        max_tokens         = 300
        overlap_percentage = 20
      }
    }
  }
}

output "kb_id" {
  description = "Module Knowledge Base ID (for Retrieve calls and publish_modules.py --ingest)."
  value       = aws_bedrockagent_knowledge_base.modules.id
}

output "kb_data_source_id" {
  description = "Data source ID of the module Knowledge Base."
  value       = aws_bedrockagent_data_source.registry_kb_docs.data_source_id
}
