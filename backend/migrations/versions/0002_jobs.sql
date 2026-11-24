CREATE TABLE jobs (
	id TEXT NOT NULL, 
	kind TEXT NOT NULL, 
	scope TEXT NOT NULL, 
	queue TEXT NOT NULL, 
	batch_id TEXT, 
	record_id TEXT, 
	source_id TEXT, 
	status TEXT DEFAULT 'queued' NOT NULL, 
	payload JSONB NOT NULL, 
	result JSONB, 
	total INTEGER DEFAULT '0' NOT NULL, 
	processed INTEGER DEFAULT '0' NOT NULL, 
	attempt INTEGER DEFAULT '0' NOT NULL, 
	error TEXT DEFAULT '' NOT NULL, 
	error_code INTEGER, 
	external_call BOOLEAN DEFAULT false NOT NULL, 
	lease_until TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id)
);

CREATE UNIQUE INDEX jobs_active_scope ON jobs (scope) WHERE status IN ('queued','running');

CREATE INDEX jobs_batch ON jobs (batch_id);

CREATE INDEX jobs_listing ON jobs (created_at, id);

CREATE INDEX jobs_stale ON jobs (lease_until) WHERE status='running';

CREATE TABLE job_outbox (
	job_id TEXT NOT NULL, 
	publish_after TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (job_id), 
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE
);

CREATE INDEX job_outbox_publish_after ON job_outbox (publish_after);
