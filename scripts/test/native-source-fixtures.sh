# Sourced only by the admitted hosted Native runner; all effects are private.
start_native_sources() {
    [[ "$MODE" == source || "$MODE" == runtime || "$MODE" == full ]] || return 2
    for port in 55433 59000 59001 22222; do
        [[ -z "$(ss -Hltn "sport = :$port")" ]] || { echo "Source fixture port occupied" >&2; return 3; }
    done
    # Preserve the existing source fixture PostgreSQL identity and dataset;
    # this is a second private cluster, not the product/pytest catalog.
    printf '%s\n' gdc_fixture_pw > "$WORK/query-password"
    mkdir -m 700 "$WORK/query-socket"
    "$PG_BIN/initdb" -D "$WORK/query-data" -U gdc_fixture --auth=scram-sha-256 --pwfile="$WORK/query-password" -E UTF8 --locale=C.UTF-8 > "$EVIDENCE/query-initdb.log" 2>&1
    rm -- "$WORK/query-password"
    printf '%s\n' 'local all gdc_fixture scram-sha-256' 'host gdc_query_fixture gdc_fixture 127.0.0.1/32 scram-sha-256' > "$WORK/query-data/pg_hba.conf"
    "$PG_BIN/pg_ctl" -D "$WORK/query-data" -l "$EVIDENCE/query-postgres.log" -o "-p 55433 -c listen_addresses=127.0.0.1 -c unix_socket_directories=$WORK/query-socket -c unix_socket_permissions=0700" -w start
    local query=("$PG_BIN/psql" -XAt -v ON_ERROR_STOP=1 -h "$WORK/query-socket" -p 55433 -U gdc_fixture -d postgres)
    [[ "$(PGPASSWORD=gdc_fixture_pw "${query[@]}" -c 'SHOW data_directory')" == "$WORK/query-data" ]] || return 3
    PGPASSWORD=gdc_fixture_pw "${query[@]}" -c 'CREATE DATABASE gdc_query_fixture OWNER gdc_fixture' >/dev/null
    export SOURCE_E2E_PG_FIXTURE_HOST=127.0.0.1 SOURCE_E2E_PG_FIXTURE_PORT=55433 SOURCE_E2E_PG_FIXTURE_URL=postgresql://gdc_fixture:gdc_fixture_pw@127.0.0.1:55433/gdc_query_fixture
    # Same existing pinned MinIO binary, not a replacement S3 emulator.
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --max-time 180 \
        https://github.com/minio/minio/releases/download/RELEASE.2025-04-22T22-12-26Z/minio.linux-amd64.RELEASE.2025-04-22T22-12-26Z -o "$WORK/minio"
    printf '%s  %s\n' 53e2a2cb16c5366ea6fbbc479c19ddb4c6a0948273e752f740fb1fbf27bb817c "$WORK/minio" | sha256sum -c -
    chmod 700 "$WORK/minio"
    mkdir -m 700 "$WORK/s3" "$WORK/sftp" "$WORK/sftp/upload"
    export SOURCE_E2E_MINIO_HOST=127.0.0.1 SOURCE_E2E_MINIO_PORT=59000 SOURCE_E2E_MINIO_ENDPOINT=http://127.0.0.1:59000
    export SOURCE_E2E_MINIO_ACCESS_KEY=gdcminioaccess SOURCE_E2E_MINIO_SECRET_KEY=gdcminioaccesssecret12 SOURCE_E2E_MINIO_BUCKET=gdc-source-e2e
    MINIO_ROOT_USER="$SOURCE_E2E_MINIO_ACCESS_KEY" MINIO_ROOT_PASSWORD="$SOURCE_E2E_MINIO_SECRET_KEY" MINIO_BROWSER=off "$WORK/minio" server "$WORK/s3" --address 127.0.0.1:59000 --console-address 127.0.0.1:59001 > "$EVIDENCE/minio-private.log" 2>&1 &
    MINIO_PID=$!
    export SOURCE_E2E_SFTP_HOST=127.0.0.1 SOURCE_E2E_SFTP_PORT=22222 SOURCE_E2E_SFTP_USER=gdc SOURCE_E2E_SFTP_PASSWORD=devlab123
    export DRC_NATIVE_SFTP_ROOT="$WORK/sftp"
    "$PY" scripts/test/native-sftp-fixture.py "$DRC_NATIVE_SFTP_ROOT" > "$EVIDENCE/sftp-private.log" 2>&1 &
    SFTP_PID=$!
    local ready=0
    for _ in $(seq 1 40); do
        kill -0 "$MINIO_PID" && kill -0 "$SFTP_PID" || return 3
        if curl --noproxy '*' -fsS --max-time 2 "$SOURCE_E2E_MINIO_ENDPOINT/minio/health/ready" >/dev/null && [[ -n "$(ss -Hltn 'sport = :22222')" ]]; then ready=1; break; fi
        sleep 1
    done
    [[ "$ready" == 1 ]] || return 3
    "$PY" scripts/test/native-source-seed.py
}
