-- Baseline schema for PostgreSQL 16: the part of docs/architecture/03-data-model.md that the
-- localhost version uses. Later migrations add the remaining tables (caches, snapshots, discovery,
-- takedowns, accounts). Monthly partitions are created by app/ingestion/housekeeping.py.

-- ---------- enums (stable value sets only) ----------
CREATE TYPE legal_tier      AS ENUM ('t0_documented','t1_structured','t2_undocumented','t3_excluded');
CREATE TYPE target_status   AS ENUM ('candidate','active','paused','quarantined','dead','opted_out');
CREATE TYPE crawl_outcome   AS ENUM ('success','not_modified','partial','http_error','network_error',
                                     'rate_limited','robots_disallowed','blocked','gone','parse_error','timeout');
CREATE TYPE job_status      AS ENUM ('active','expired','hidden','removed');
CREATE TYPE workplace_type  AS ENUM ('onsite','hybrid','remote','unknown');
CREATE TYPE employment_type AS ENUM ('full_time','part_time','contract','temporary','internship',
                                     'apprenticeship','working_student','volunteer','other');
CREATE TYPE seniority_level AS ENUM ('intern','entry','junior','mid','senior','staff','principal',
                                     'lead','manager','director','vp','executive','unknown');
CREATE TYPE pay_period      AS ENUM ('hour','day','week','month','year');
CREATE TYPE field_method    AS ENUM ('structured','rule','llm','manual');

CREATE FUNCTION set_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END $$;

-- ---------- reference data ----------
CREATE TABLE source (
  id                  text PRIMARY KEY,                 -- 'greenhouse','lever','workday','jsonld','jobtech'
  name                text NOT NULL,
  kind                text NOT NULL CHECK (kind IN ('ats_api','ats_feed','career_site_json',
                                                    'structured_data','gov_api')),
  legal_tier          legal_tier NOT NULL,
  enabled             boolean NOT NULL DEFAULT false,   -- global kill switch; off until legal review
  default_delay_ms    integer NOT NULL DEFAULT 1000 CHECK (default_delay_ms >= 200),
  detail_refresh      interval,                         -- e.g. '14 days' for JSON-LD job pages without a lastmod
  terms_url           text,
  terms_reviewed_at   date,
  notes               text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CHECK (NOT (enabled AND legal_tier = 't3_excluded'))
);

CREATE TABLE place (                                    -- GeoNames-derived gazetteer subset
  id            bigint PRIMARY KEY,                     -- GeoNames id; negative ids = custom regions (EU, EMEA, US-remote)
  kind          text NOT NULL CHECK (kind IN ('city','admin2','admin1','country','region')),
  name          text NOT NULL,                          -- English display name
  ascii_name    text NOT NULL,
  slug          text NOT NULL UNIQUE,                   -- 'berlin-de', 'california-us', 'germany'
  country_code  char(2),                                -- NULL for multi-country regions
  admin1_code   text,
  parent_id     bigint REFERENCES place(id),
  lat           double precision,
  lon           double precision,
  population    bigint,
  timezone      text,
  CHECK ((lat IS NULL) = (lon IS NULL))
);
CREATE INDEX place_parent_idx ON place (parent_id);
CREATE INDEX place_country_kind_idx ON place (country_code, kind);

CREATE TABLE place_member (                             -- regions -> countries (e.g. EU -> DE, FR, ...)
  region_id   bigint NOT NULL REFERENCES place(id),
  member_id   bigint NOT NULL REFERENCES place(id),
  PRIMARY KEY (region_id, member_id)
);

CREATE TABLE occupation_category (                      -- ~25 product categories for filters and landing pages
  slug        text PRIMARY KEY,                         -- 'engineering', 'nursing'; unique across occupation slugs too (seed check)
  name_en     text NOT NULL,
  sort_order  smallint NOT NULL DEFAULT 0
);

CREATE TABLE occupation (                               -- ESCO occupations (ISCO-08 based)
  id             integer PRIMARY KEY,
  esco_uri       text NOT NULL UNIQUE,
  isco_code      char(4) NOT NULL,                      -- ISCO-08 unit group
  name_en        text NOT NULL,
  slug           text NOT NULL UNIQUE,                  -- 'software-developer'
  category_slug  text NOT NULL REFERENCES occupation_category(slug)
);
CREATE INDEX occupation_category_idx ON occupation (category_slug);

CREATE TABLE fx_rate (                                  -- ECB reference rates, EUR base
  rate_date  date NOT NULL,
  currency   char(3) NOT NULL,
  per_eur    numeric(18,8) NOT NULL CHECK (per_eur > 0),
  PRIMARY KEY (rate_date, currency)
);

-- ---------- companies ----------
CREATE TABLE company (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  slug              text NOT NULL UNIQUE,
  name              text NOT NULL,
  primary_domain    text UNIQUE,                        -- registrable domain (eTLD+1)
  website_url       text,
  description       text,                               -- Wikidata short description (CC0) only, never the employer's text
  hq_country        char(2),
  hq_place_id       bigint REFERENCES place(id),
  employee_range    int4range,
  industry          text,
  wikidata_qid      text UNIQUE,
  lei               char(20) UNIQUE,
  is_agency         boolean NOT NULL DEFAULT false,     -- staffing or recruitment agency (04 §10); 'hide agencies' filter
  crawl_tier        smallint NOT NULL DEFAULT 3 CHECK (crawl_tier BETWEEN 1 AND 3),
  status            text NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','inactive','opted_out','merged')),
  merged_into_id    bigint REFERENCES company(id),
  active_job_count  integer NOT NULL DEFAULT 0,         -- maintained by reconciler
  opted_out_at      timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  CHECK ((status = 'merged') = (merged_into_id IS NOT NULL))
);
CREATE INDEX company_name_lower_idx ON company (lower(name) text_pattern_ops);   -- admin prefix lookup
CREATE INDEX company_directory_idx ON company (lower(name), id)
  WHERE status = 'active' AND active_job_count > 0;                               -- A-Z directory, keyset
CREATE TRIGGER company_updated_at BEFORE UPDATE ON company FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------- crawling ----------
CREATE TABLE crawl_host (                               -- politeness state per host or cluster key
  host               text PRIMARY KEY,                  -- 'boards-api.greenhouse.io' or 'cluster:workday:wd5'
  cluster_key        text REFERENCES crawl_host(host),
  robots_txt         text,
  robots_status      smallint,                          -- HTTP status of last robots fetch
  robots_fetched_at  timestamptz,
  robots_expires_at  timestamptz,
  content_signal     jsonb,                             -- {"search":"yes","ai-input":"no",...}
  crawl_delay_ms     integer NOT NULL DEFAULT 1000 CHECK (crawl_delay_ms >= 200),
  max_concurrency    smallint NOT NULL DEFAULT 1,
  next_allowed_at    timestamptz NOT NULL DEFAULT now(),
  backoff_until      timestamptz,
  consecutive_429    smallint NOT NULL DEFAULT 0,
  updated_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE crawl_target (                             -- one board / feed / career site
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  company_id            bigint REFERENCES company(id),  -- NULL for multi-employer feeds (Workable, gov APIs)
  source_id             text NOT NULL REFERENCES source(id),
  external_key          text NOT NULL,                  -- board token, 'tenant|wd5|site', feed URL
  endpoint_url          text NOT NULL,
  host                  text NOT NULL REFERENCES crawl_host(host),
  status                target_status NOT NULL DEFAULT 'candidate',
  status_reason         text,
  tier                  smallint NOT NULL DEFAULT 3 CHECK (tier BETWEEN 1 AND 3),
  min_interval          interval NOT NULL DEFAULT '20 hours',
  next_crawl_at         timestamptz NOT NULL DEFAULT now(),
  lease_owner           text,
  lease_expires_at      timestamptz,
  last_attempt_at       timestamptz,
  last_success_at       timestamptz,                    -- "verified at" for all its active jobs
  last_change_at        timestamptz,
  last_outcome          crawl_outcome,
  consecutive_failures  integer NOT NULL DEFAULT 0,
  http_etag             text,
  http_last_modified    text,
  listing_hash          bytea,
  active_job_count      integer NOT NULL DEFAULT 0,
  adapter_config        jsonb NOT NULL DEFAULT '{}',    -- e.g. {"eu": true} for Lever EU, locale for Workday
  discovered_via        text,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source_id, external_key)
);
CREATE INDEX crawl_target_due_idx     ON crawl_target (tier, next_crawl_at) WHERE status = 'active';
CREATE INDEX crawl_target_company_idx ON crawl_target (company_id);
CREATE INDEX crawl_target_stale_idx   ON crawl_target (last_success_at) WHERE status = 'active';
CREATE INDEX crawl_target_host_idx    ON crawl_target (host);
CREATE TRIGGER crawl_target_updated_at BEFORE UPDATE ON crawl_target FOR EACH ROW EXECUTE FUNCTION set_updated_at();

CREATE TABLE crawl_run (                                -- one row per attempt; ~70k/day at 40k
  id                bigint GENERATED ALWAYS AS IDENTITY,
  target_id         bigint NOT NULL REFERENCES crawl_target(id),
  started_at        timestamptz NOT NULL,
  finished_at       timestamptz,
  outcome           crawl_outcome,
  http_status       smallint,
  requests          integer NOT NULL DEFAULT 0,
  bytes_received    bigint  NOT NULL DEFAULT 0,
  listing_complete  boolean,
  jobs_seen         integer NOT NULL DEFAULT 0,
  jobs_new          integer NOT NULL DEFAULT 0,
  jobs_updated      integer NOT NULL DEFAULT 0,
  jobs_expired      integer NOT NULL DEFAULT 0,
  jobs_failed       integer NOT NULL DEFAULT 0,
  guard_tripped     boolean NOT NULL DEFAULT false,     -- mass-drop guard held expiries
  error_code        text,
  error_detail      text,
  worker_id         text,
  PRIMARY KEY (id, started_at)
) PARTITION BY RANGE (started_at);
CREATE INDEX crawl_run_target_idx ON crawl_run (target_id, started_at DESC);

-- ---------- jobs ----------
CREATE TABLE dedup_cluster (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  company_id        bigint NOT NULL REFERENCES company(id),
  cluster_key       bytea NOT NULL,                     -- SHA-256 of (title_normalized, seniority, workplace), see 04 §9
  canonical_job_id  bigint,                             -- FK added below (circular)
  member_count      integer NOT NULL DEFAULT 1 CHECK (member_count >= 1),
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (company_id, cluster_key)                      -- the grouping lookup
);

CREATE TABLE job_posting (
  id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  target_id              bigint NOT NULL REFERENCES crawl_target(id),
  source_id              text   NOT NULL REFERENCES source(id),      -- denormalized from target
  company_id             bigint NOT NULL REFERENCES company(id),
  external_id            text   NOT NULL,
  status                 job_status NOT NULL DEFAULT 'active',
  status_reason          text CHECK (status_reason IN ('missing_from_listing','source_gone','http_gone',
                                     'valid_through_passed','unverified','quality','takedown','company_opt_out')),
  -- provenance and attribution (required for every job)
  source_url             text NOT NULL,                  -- posting page on the company's ATS; every card links here
  attribution            text NOT NULL,                  -- e.g. 'Stripe careers (via Greenhouse)'
  -- as received
  title_raw              text NOT NULL,                  -- shown to users exactly as the employer wrote it
  department_raw         text,
  employment_type_raw    text,
  -- normalized (04)
  title_normalized       text,
  occupation_id          integer REFERENCES occupation(id),
  occupation_method      field_method,
  seniority              seniority_level NOT NULL DEFAULT 'unknown',  -- from the title or a source field only
  employment_types       employment_type[] NOT NULL DEFAULT '{}',
  workplace              workplace_type  NOT NULL DEFAULT 'unknown',
  remote_scope           text[] NOT NULL DEFAULT '{}',   -- ISO-3166 alpha-2 codes or region slugs ('EU','WORLD')
  language               text,                           -- BCP 47: source field, else detected from the title; NULL if unsure
  salary_min_usd_year    integer CHECK (salary_min_usd_year > 0),   -- denormalized from primary job_salary
  salary_max_usd_year    integer CHECK (salary_max_usd_year > 0),
  -- time
  posted_at              timestamptz,                    -- per source; may predate first_seen_at
  source_updated_at      timestamptz,
  valid_through          timestamptz,
  first_seen_at          timestamptz NOT NULL DEFAULT now(),
  listed_at              timestamptz GENERATED ALWAYS AS (COALESCE(posted_at, first_seen_at)) STORED,
  expired_at             timestamptz,
  -- change detection, dedup, pipeline state
  content_hash           bytea  NOT NULL,
  cluster_id             bigint REFERENCES dedup_cluster(id) ON DELETE SET NULL,
  is_canonical           boolean NOT NULL DEFAULT true,
  quality_flags          text[] NOT NULL DEFAULT '{}',   -- 'evergreen','title_suspicious',... (04 §10)
  normalizer_version     smallint NOT NULL,
  last_crawl_run_id      bigint,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  UNIQUE (target_id, external_id),
  CHECK ((status = 'active') = (expired_at IS NULL) OR status = 'hidden'),
  CHECK (salary_min_usd_year IS NULL OR salary_max_usd_year IS NULL OR salary_min_usd_year <= salary_max_usd_year)
);
-- company page: active canonical jobs, newest first, keyset pagination
CREATE INDEX job_company_active_idx ON job_posting (company_id, listed_at DESC, id DESC)
  WHERE status = 'active' AND is_canonical;
-- reconciler: active ids per target (the UNIQUE index covers lookups by key)
CREATE INDEX job_target_active_idx ON job_posting (target_id) WHERE status = 'active';
CREATE INDEX job_cluster_idx ON job_posting (cluster_id) WHERE cluster_id IS NOT NULL;
-- write back an occupation once its title is resolved in title_occupation_cache
CREATE INDEX job_unclassified_idx ON job_posting (title_normalized) WHERE status = 'active' AND occupation_id IS NULL;
-- retention
CREATE INDEX job_expired_idx ON job_posting (expired_at) WHERE status IN ('expired','removed');
CREATE TRIGGER job_posting_updated_at BEFORE UPDATE ON job_posting FOR EACH ROW EXECUTE FUNCTION set_updated_at();

ALTER TABLE dedup_cluster
  ADD CONSTRAINT dedup_cluster_canonical_fk FOREIGN KEY (canonical_job_id)
  REFERENCES job_posting(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE job_posting_location (
  job_id     bigint   NOT NULL REFERENCES job_posting(id) ON DELETE CASCADE,
  ordinal    smallint NOT NULL,                         -- 0 = primary
  raw        text     NOT NULL,
  place_id   bigint REFERENCES place(id),               -- NULL if unresolved
  method     field_method,
  PRIMARY KEY (job_id, ordinal)
);
CREATE INDEX job_location_place_idx ON job_posting_location (place_id);
CREATE INDEX job_location_unresolved_idx ON job_posting_location (job_id) WHERE place_id IS NULL;

CREATE TABLE job_salary (                               -- only pay stated in the job list; most jobs have no row
  job_id          bigint   NOT NULL REFERENCES job_posting(id) ON DELETE CASCADE,
  ordinal         smallint NOT NULL,                    -- 0 = primary (drives the USD columns on job_posting)
  currency        char(3)  NOT NULL,
  period          pay_period NOT NULL,
  min_amount      numeric(12,2),
  max_amount      numeric(12,2),
  place_id        bigint REFERENCES place(id),          -- location-specific pay band (US pay-transparency ranges)
  method          field_method NOT NULL,
  raw             text,
  min_usd_year    integer,
  max_usd_year    integer,
  fx_date         date,
  PRIMARY KEY (job_id, ordinal),
  CHECK (min_amount IS NOT NULL OR max_amount IS NOT NULL),
  CHECK (min_amount IS NULL OR max_amount IS NULL OR min_amount <= max_amount)
);

CREATE TABLE job_event (                                -- append-only history; 90-day retention
  id             bigint GENERATED ALWAYS AS IDENTITY,
  job_id         bigint NOT NULL,                       -- no FK: history outlives hard delete until partition drop
  occurred_at    timestamptz NOT NULL DEFAULT now(),
  event          text NOT NULL CHECK (event IN ('created','updated','expired','reactivated','hidden',
                                                'unhidden','removed','merged','normalized')),
  crawl_run_id   bigint,
  changed_fields text[],
  PRIMARY KEY (id, occurred_at)
) PARTITION BY RANGE (occurred_at);
CREATE INDEX job_event_job_idx ON job_event (job_id, occurred_at DESC);

CREATE TABLE search_outbox (                            -- transactional outbox -> Meilisearch
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  index_name  text   NOT NULL CHECK (index_name IN ('jobs','companies')),
  entity_id   bigint NOT NULL,
  op          text   NOT NULL CHECK (op IN ('upsert','delete')),
  enqueued_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ingest_error (                             -- dead letters for stages below the target level
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  target_id      bigint REFERENCES crawl_target(id) ON DELETE CASCADE,
  stage          text NOT NULL CHECK (stage IN ('fetch','parse','normalize','geocode','dedup','index','llm')),
  external_id    text,
  error_class    text NOT NULL,
  message        text,
  crawl_run_id   bigint,
  snapshot_key   text,
  occurrences    integer NOT NULL DEFAULT 1,
  first_seen_at  timestamptz NOT NULL DEFAULT now(),
  last_seen_at   timestamptz NOT NULL DEFAULT now(),
  resolved_at    timestamptz,
  UNIQUE NULLS NOT DISTINCT (target_id, stage, external_id, error_class)
);
CREATE INDEX ingest_error_open_idx ON ingest_error (stage, error_class) WHERE resolved_at IS NULL;
