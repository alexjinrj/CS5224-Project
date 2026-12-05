-- New single-database runtime in spip_tenant. Existing app tables and both old databases remain intact.
CREATE SCHEMA IF NOT EXISTS runtime;
CREATE SCHEMA IF NOT EXISTS baseline;
CREATE SCHEMA IF NOT EXISTS tenant;
REVOKE ALL ON SCHEMA runtime, baseline, tenant FROM PUBLIC;
CREATE TABLE runtime.observation (
tenant_id text,
entity_id text,
entity_name text,
postal_code text,
property_type text,
region text,
reporting_scope text,
reporting_year integer,
metric_code text,
standardised_value double precision,
canonical_unit text,
comparability_status text,
source_reference text,
gross_floor_area_sqm double precision,
raw_value text,
raw_unit text,
operational_boundary text,
measurement_boundary text,
parent_entity_id text,
boundary_note text,
source_location text,PRIMARY KEY(tenant_id,entity_id,reporting_year,reporting_scope,metric_code)) PARTITION BY LIST(tenant_id);
CREATE TABLE baseline.observation PARTITION OF runtime.observation FOR VALUES IN ('PUBLIC');
CREATE TABLE tenant.observation PARTITION OF runtime.observation DEFAULT;
CREATE INDEX observation_identity ON runtime.observation(tenant_id,entity_id,reporting_scope,reporting_year,metric_code);
CREATE INDEX observation_measurement_group ON runtime.observation(tenant_id,reporting_scope,reporting_year,metric_code,COALESCE(NULLIF(parent_entity_id,''),entity_id));
SET LOCAL search_path TO runtime, pg_catalog;
CREATE TABLE state(key text PRIMARY KEY,value text NOT NULL);
INSERT INTO state VALUES ('revision','0');
CREATE TABLE data_import(import_id text PRIMARY KEY,tenant_id text NOT NULL,filename text NOT NULL,
 original_csv bytea NOT NULL,summary text NOT NULL,created_at text DEFAULT (CURRENT_TIMESTAMP::text));

CREATE TABLE IF NOT EXISTS cohort_meta (signature TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS cohort_value (
    owner TEXT NOT NULL, cohort TEXT NOT NULL, member TEXT NOT NULL,
    value double precision NOT NULL, PRIMARY KEY(owner, cohort, member)
) PARTITION BY LIST(owner);
CREATE TABLE baseline.cohort_value PARTITION OF cohort_value FOR VALUES IN ('PUBLIC');
CREATE TABLE tenant.cohort_value PARTITION OF cohort_value DEFAULT;
CREATE INDEX IF NOT EXISTS cohort_value_order ON cohort_value(owner, cohort, value, member);
CREATE TABLE IF NOT EXISTS cohort_stats (
    owner TEXT NOT NULL, cohort TEXT NOT NULL, n INTEGER NOT NULL, total double precision NOT NULL,
    pivot_value double precision, pivot_member TEXT, pivot_rank INTEGER NOT NULL,
    previous_value double precision, upper_value double precision, next_value double precision,
    PRIMARY KEY(owner, cohort)
) PARTITION BY LIST(owner);
CREATE TABLE baseline.cohort_stats PARTITION OF cohort_stats FOR VALUES IN ('PUBLIC');
CREATE TABLE tenant.cohort_stats PARTITION OF cohort_stats DEFAULT;

CREATE TABLE IF NOT EXISTS upload_job (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, job_id TEXT UNIQUE NOT NULL,
    tenant_id TEXT NOT NULL, filename TEXT NOT NULL, original_csv bytea NOT NULL,
    idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED', stage TEXT NOT NULL DEFAULT 'QUEUED',
    dispatch_status TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0,
    dispatch_token TEXT, dispatch_until double precision NOT NULL DEFAULT 0,
    lease_token TEXT, lease_until double precision, summary TEXT, error TEXT,
    created_at TEXT NOT NULL DEFAULT (CURRENT_TIMESTAMP::text),
    updated_at TEXT NOT NULL DEFAULT (CURRENT_TIMESTAMP::text),
    UNIQUE(tenant_id,idempotency_key)
);
CREATE INDEX IF NOT EXISTS upload_job_tenant_order ON upload_job(tenant_id,sequence,status);
CREATE INDEX IF NOT EXISTS upload_job_outbox ON upload_job(dispatch_status,status,sequence);
CREATE INDEX IF NOT EXISTS upload_job_unfinished ON upload_job(tenant_id,sequence)
    WHERE status NOT IN ('SUCCEEDED','FAILED');
ALTER TABLE observation ENABLE ROW LEVEL SECURITY;
ALTER TABLE observation FORCE ROW LEVEL SECURITY;
CREATE POLICY observation_read ON observation FOR SELECT USING (tenant_id='PUBLIC' OR tenant_id=current_setting('app.tenant_id',true) OR current_user='spip_tenant_migrator');
CREATE POLICY observation_write ON observation FOR ALL USING ((tenant_id=current_setting('app.tenant_id',true) AND tenant_id<>'PUBLIC') OR current_user='spip_tenant_migrator') WITH CHECK ((tenant_id=current_setting('app.tenant_id',true) AND tenant_id<>'PUBLIC') OR current_user='spip_tenant_migrator');
ALTER TABLE cohort_value ENABLE ROW LEVEL SECURITY;
ALTER TABLE cohort_value FORCE ROW LEVEL SECURITY;
CREATE POLICY cohort_value_read ON cohort_value FOR SELECT USING (owner='PUBLIC' OR owner=current_setting('app.tenant_id',true) OR current_user='spip_tenant_migrator');
CREATE POLICY cohort_value_write ON cohort_value FOR ALL USING ((owner=current_setting('app.tenant_id',true) AND owner<>'PUBLIC') OR current_user='spip_tenant_migrator') WITH CHECK ((owner=current_setting('app.tenant_id',true) AND owner<>'PUBLIC') OR current_user='spip_tenant_migrator');
ALTER TABLE cohort_stats ENABLE ROW LEVEL SECURITY;
ALTER TABLE cohort_stats FORCE ROW LEVEL SECURITY;
CREATE POLICY cohort_stats_read ON cohort_stats FOR SELECT USING (owner='PUBLIC' OR owner=current_setting('app.tenant_id',true) OR current_user='spip_tenant_migrator');
CREATE POLICY cohort_stats_write ON cohort_stats FOR ALL USING ((owner=current_setting('app.tenant_id',true) AND owner<>'PUBLIC') OR current_user='spip_tenant_migrator') WITH CHECK ((owner=current_setting('app.tenant_id',true) AND owner<>'PUBLIC') OR current_user='spip_tenant_migrator');
ALTER TABLE upload_job ENABLE ROW LEVEL SECURITY;
ALTER TABLE upload_job FORCE ROW LEVEL SECURITY;
CREATE POLICY upload_job_read ON upload_job FOR SELECT USING (tenant_id=current_setting('app.tenant_id',true) OR current_user='spip_tenant_migrator');
CREATE POLICY upload_job_write ON upload_job FOR ALL USING ((tenant_id=current_setting('app.tenant_id',true) AND tenant_id<>'PUBLIC') OR current_user='spip_tenant_migrator') WITH CHECK ((tenant_id=current_setting('app.tenant_id',true) AND tenant_id<>'PUBLIC') OR current_user='spip_tenant_migrator');
ALTER TABLE data_import ENABLE ROW LEVEL SECURITY;
ALTER TABLE data_import FORCE ROW LEVEL SECURITY;
CREATE POLICY data_import_read ON data_import FOR SELECT USING (tenant_id=current_setting('app.tenant_id',true) OR current_user='spip_tenant_migrator');
CREATE POLICY data_import_write ON data_import FOR ALL USING ((tenant_id=current_setting('app.tenant_id',true) AND tenant_id<>'PUBLIC') OR current_user='spip_tenant_migrator') WITH CHECK ((tenant_id=current_setting('app.tenant_id',true) AND tenant_id<>'PUBLIC') OR current_user='spip_tenant_migrator');
ALTER TABLE state ENABLE ROW LEVEL SECURITY;
ALTER TABLE state FORCE ROW LEVEL SECURITY;
CREATE POLICY state_read ON state FOR SELECT USING (key IN ('baseline','revision') OR key='revision:'||current_setting('app.tenant_id',true) OR current_user='spip_tenant_migrator');
CREATE POLICY state_write ON state FOR ALL USING (key='revision:'||current_setting('app.tenant_id',true) OR current_user='spip_tenant_migrator') WITH CHECK (key='revision:'||current_setting('app.tenant_id',true) OR current_user='spip_tenant_migrator');
-- Operator-only access for copying existing private rows; runtime logins receive no new access to these old tables.
CREATE POLICY observation_runtime_migration ON app.observation FOR SELECT TO spip_tenant_migrator USING (true);
CREATE POLICY membership_runtime_migration ON app.tenant_membership FOR SELECT TO spip_tenant_migrator USING (true);

-- Only metadata crosses tenant contexts. No payload/result/observation columns are returned.
CREATE FUNCTION reserve_dispatch() RETURNS TABLE(job_id text,tenant_id text,dispatch_token text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=runtime,pg_catalog AS $$
DECLARE ts double precision := extract(epoch FROM clock_timestamp());
BEGIN
 PERFORM pg_advisory_xact_lock_shared(5224,3);
 WITH expired AS (
  SELECT j.job_id FROM upload_job j WHERE j.status='RUNNING' AND COALESCE(j.lease_until,0)<=ts
  FOR UPDATE SKIP LOCKED
 ) UPDATE upload_job j SET
 status=CASE WHEN attempts>=5 THEN 'FAILED' ELSE 'QUEUED' END,
 stage=CASE WHEN attempts>=5 THEN 'FAILED' ELSE 'QUEUED' END,
 error=CASE WHEN attempts>=5 THEN 'Processing lease expired after retries.' ELSE 'Processing lease expired; retrying.' END,
 dispatch_status='PENDING',dispatch_token=NULL,dispatch_until=0,lease_token=NULL,lease_until=NULL,
 updated_at=clock_timestamp()::text
 FROM expired e WHERE j.job_id=e.job_id;
 RETURN QUERY WITH heads AS (
  SELECT j.job_id FROM upload_job j WHERE j.status='QUEUED' AND j.dispatch_until<=ts
   AND NOT EXISTS(SELECT 1 FROM upload_job e WHERE e.tenant_id=j.tenant_id AND e.sequence<j.sequence AND e.status NOT IN ('SUCCEEDED','FAILED'))
   ORDER BY j.sequence LIMIT 20 FOR UPDATE OF j SKIP LOCKED
 ), reserved AS (
  UPDATE upload_job j SET dispatch_token=gen_random_uuid()::text,dispatch_until=ts+300
  FROM heads h WHERE j.job_id=h.job_id RETURNING j.job_id,j.tenant_id,j.dispatch_token
 ) SELECT r.job_id,r.tenant_id,r.dispatch_token FROM reserved r;
END $$;
REVOKE ALL ON FUNCTION reserve_dispatch() FROM PUBLIC;
GRANT USAGE ON SCHEMA runtime TO spip_api,spip_worker;
GRANT SELECT ON observation,cohort_value,cohort_stats,state,cohort_meta,upload_job,data_import TO spip_api,spip_worker;
GRANT INSERT(job_id,tenant_id,filename,original_csv,idempotency_key,request_hash) ON upload_job TO spip_api;
GRANT UPDATE(dispatch_status,dispatch_token,dispatch_until) ON upload_job TO spip_api;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA runtime TO spip_api,spip_worker;
GRANT INSERT,UPDATE,DELETE ON observation,cohort_value,cohort_stats,state TO spip_worker;
GRANT UPDATE ON upload_job TO spip_worker;
GRANT INSERT ON data_import TO spip_worker;
GRANT EXECUTE ON FUNCTION reserve_dispatch() TO spip_api,spip_worker;
GRANT USAGE ON SCHEMA app TO spip_api;
GRANT SELECT ON app.tenant_membership TO spip_api;
