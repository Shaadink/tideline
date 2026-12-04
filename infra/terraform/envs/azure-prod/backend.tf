# State lives in a storage account created by hand once, before the first plan, because state
# cannot live in the thing it describes. The values are supplied by `terraform init -backend-config`
# so no subscription or account name is committed.
#
#   terraform init \
#     -backend-config=resource_group_name=tideline-tfstate \
#     -backend-config=storage_account_name=<account> \
#     -backend-config=container_name=tfstate \
#     -backend-config=key=azure-prod.tfstate
#
# Until that account exists, `terraform init` with no backend config keeps state in this directory,
# which is why `*.tfstate*` is git-ignored.
terraform {
  backend "azurerm" {}
}
