set -eu
# The wrapper includes the repository URL in its installation path. Persist the
# successful URL so the verify step reuses that installation instead of downloading again.
: "${GITHUB_ENV:?GITHUB_ENV must point to the GitHub Actions environment file}"
primary_repository=${MVNW_REPOURL:-https://repo.maven.apache.org/maven2}
fallback_repository=https://maven-central.storage-download.googleapis.com/maven2
for attempt in 1 2 3; do
  repository=$primary_repository
  if [ "$attempt" -gt 1 ]; then repository=$fallback_repository; fi
  echo "Maven bootstrap attempt $attempt/3 via $repository"
  if MVNW_REPOURL="$repository" MVNW_VERBOSE=true bash mvnw -v; then
    printf 'MVNW_REPOURL=%s\n' "$repository" >> "$GITHUB_ENV"
    exit 0
  fi
  if [ "$attempt" -eq 3 ]; then exit 1; fi
  delay=$((attempt * 10))
  echo "Maven bootstrap failed; retrying via mirror in $delay seconds ($attempt/3)." >&2
  sleep "$delay"
done
