# Moving Keycloak from 26.0.x to 26.8.x

Keycloak 26.2 changed the default credentials of its H2 `dev-file` database and
does not support opening a database created before that. An install made on
26.0.x therefore does not move to 26.8.x by restarting on the new image: it
moves its Keycloak data by export and import. The steps, in order:

1. Back up both volumes with the commands in
   [Backup and restore](DEPLOY_STANDALONE.md#backup-and-restore).
2. With the stack still on the **old** release, stop Keycloak and export the
   realm with its users:

   ```sh
   docker compose -f deploy/standalone/compose.yaml stop keycloak
   docker compose -f deploy/standalone/compose.yaml run --rm keycloak export --dir /opt/keycloak/data/export --realm pipeline --users realm_file
   ```

3. Copy the export out of the volume to the host. The realm file is written
   as `pipeline-realm.json` in that directory:

   ```sh
   mkdir -p ~/backup/keycloak-export
   docker run --rm \
     -v pipeline-standalone_keycloak-data:/data:ro \
     -v ~/backup/keycloak-export:/out \
     alpine sh -c 'cp -r /data/export/. /out/'
   ```

4. Move to the new release (`git pull`), rebuild the pipeline image, remove
   **only** the `keycloak-data` volume, and start the stack once with the
   exported realm file mounted in place of the rendered one. The
   `STANDALONE_REALM_FILE=` prefix applies to this one start; `.env` is not
   changed:

   ```sh
   git pull
   docker compose -f deploy/standalone/compose.yaml build pipeline
   docker compose -f deploy/standalone/compose.yaml rm -f keycloak
   docker volume rm pipeline-standalone_keycloak-data
   STANDALONE_REALM_FILE="$HOME/backup/keycloak-export/pipeline-realm.json" \
     docker compose -f deploy/standalone/compose.yaml up -d --wait
   ```

5. Confirm that a sign-in works (the dashboard at
   `https://${PUBLIC_HOSTNAME}:${PUBLIC_PORT:-8443}`, with a user from the export)
   and that an `mcp-token` request works:

   ```sh
   deploy/standalone/mcp-token --cacert ~/.config/pipeline/ca.crt --raw
   ```

6. Restart once more with the normal `STANDALONE_REALM_FILE` from `.env`. An
   existing realm is never re-imported, so this start only brings the stack
   back to its normal configuration:

   ```sh
   docker compose -f deploy/standalone/compose.yaml up -d --wait
   ```

Sessions do not survive the move: everyone signs in again. Users and client
secrets do. The rollback is the volume restore from step 1, run with the stack
stopped on the previous release.

Other behaviour changes users may notice after the move: refresh tokens now
follow the session idle timeout (26.8.0), "sign out from other devices" is
unchecked by default (26.3.0), and the token `sid` is no longer a UUID (26.5.0).
