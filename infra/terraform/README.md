# infra/terraform

`envs/azure-prod` and `envs/azure-dr` plus reusable `modules/`. Written in module 10 and
deployed Days 4-5 under the $180 hard cap and the $170 kill switch.

The `terraform + bundle validation` CI job skips itself until `envs/**/*.tf` exists.
`terraform apply` is never run unattended: it creates resources that cost money.
