# Contraindication model

`Contraindication` has a unique `name`, an optional `description`, and natural-key lookup.
`load_base_db_data` projects the full application catalogue. To select contraindications
and their dependencies, use `load_contraindication_data`. Both commands follow the
[reference provisioning rules](../../../../docs/wiki/dataloader_yaml_authoring.md#reference-provisioning-layers).
