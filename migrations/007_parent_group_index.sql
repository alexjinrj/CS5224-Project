-- Children of a benchmark group are found by their parent ID. A plain-column index stays usable
-- under forced RLS, unlike the expression index on COALESCE(NULLIF(parent_entity_id,''),entity_id).
CREATE INDEX observation_parent_group ON runtime.observation(tenant_id,parent_entity_id,reporting_scope,reporting_year,metric_code)
WHERE parent_entity_id IS NOT NULL;
