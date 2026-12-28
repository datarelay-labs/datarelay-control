-- Immutable initial optional Control MCP schema. No grants, users or permissions.
CREATE TABLE mcp_resource_grants (
	id VARCHAR(36) NOT NULL,
	issuer VARCHAR(2048) NOT NULL,
	resource VARCHAR(2048) NOT NULL,
	client_id VARCHAR(255) NOT NULL,
	subject INTEGER NOT NULL,
	token_epoch INTEGER NOT NULL,
	role VARCHAR(32) NOT NULL,
	mfa_verified BOOLEAN NOT NULL,
	scope VARCHAR(32) NOT NULL,
	redirect_uri VARCHAR(2048) NOT NULL,
	challenge VARCHAR(43) NOT NULL,
	expires_at BIGINT NOT NULL,
	revoked BOOLEAN NOT NULL,
	generation INTEGER NOT NULL,
	PRIMARY KEY (id),
	CHECK (generation >= 0)
);
CREATE INDEX ix_mcp_resource_grants_expires_at ON mcp_resource_grants (expires_at);

CREATE TABLE mcp_resource_proofs (
	digest VARCHAR(64) NOT NULL,
	grant_id VARCHAR(36) NOT NULL,
	kind VARCHAR(8) NOT NULL,
	generation INTEGER NOT NULL,
	expires_at BIGINT NOT NULL,
	used BOOLEAN NOT NULL,
	PRIMARY KEY (digest),
	CHECK (kind IN ('code', 'access', 'refresh')),
	FOREIGN KEY(grant_id) REFERENCES mcp_resource_grants (id) ON DELETE CASCADE
);
CREATE INDEX ix_mcp_resource_proofs_grant_id ON mcp_resource_proofs (grant_id);

CREATE TABLE mcp_resource_clients (
	key VARCHAR(64) NOT NULL,
	issuer VARCHAR(2048) NOT NULL,
	resource VARCHAR(2048) NOT NULL,
	client_id VARCHAR(255) NOT NULL,
	client_name VARCHAR(128) NOT NULL,
	kind VARCHAR(16) NOT NULL,
	redirect_uris JSON NOT NULL,
	revision BIGINT NOT NULL,
	PRIMARY KEY (key)
);


CREATE TABLE mcp_resource_client_revocations (
	key VARCHAR(64) NOT NULL,
	issuer VARCHAR(2048) NOT NULL,
	resource VARCHAR(2048) NOT NULL,
	client_id VARCHAR(255) NOT NULL,
	PRIMARY KEY (key)
);


CREATE TABLE mcp_resource_client_admission (
	key VARCHAR(64) NOT NULL,
	issuer VARCHAR(2048) NOT NULL,
	resource VARCHAR(2048) NOT NULL,
	policy JSON NOT NULL,
	window_start BIGINT NOT NULL,
	registration_used INTEGER NOT NULL,
	retrieval_used INTEGER NOT NULL,
	leases JSON NOT NULL,
	PRIMARY KEY (key)
);


CREATE TABLE mcp_browser_authorizations (
	digest VARCHAR(64) NOT NULL,
	issuer VARCHAR(2048) NOT NULL,
	resource VARCHAR(2048) NOT NULL,
	browser_digest VARCHAR(64) NOT NULL,
	binding JSON NOT NULL,
	human_digest VARCHAR(64),
	expires_at BIGINT NOT NULL,
	PRIMARY KEY (digest)
);
CREATE INDEX ix_mcp_browser_authorizations_expires_at ON mcp_browser_authorizations (expires_at);
