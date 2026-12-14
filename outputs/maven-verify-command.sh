set -euo pipefail

# MVNW_REPOURL only controls the Maven distribution, not dependency downloads.
# Retry verify once through a Central mirror only for a Central HTTP 429.
work_dir=$(mktemp -d)
trap 'rm -f "$work_dir/verify.log" "$work_dir/settings.xml"; rmdir "$work_dir"' EXIT

if bash mvnw -B -ntp -U -Dstyle.color=never verify 2>&1 | tee "$work_dir/verify.log"; then
  exit 0
else
  result=${PIPESTATUS[0]}
fi

if ! grep -Eq '\[ERROR\].*Could not transfer artifact .*from/to central \(https://repo.maven.apache.org/maven2/?\).*status code: 429' "$work_dir/verify.log"; then
  exit "$result"
fi

echo 'Maven Central returned HTTP 429; retrying verify once through the Google Central mirror.' >&2
cat > "$work_dir/settings.xml" <<'XML'
<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">
  <mirrors>
    <mirror>
      <id>google-maven-central</id>
      <url>https://maven-central.storage-download.googleapis.com/maven2/</url>
      <mirrorOf>central</mirrorOf>
    </mirror>
  </mirrors>
</settings>
XML

# -U retries dependency resolutions cached as failed by the first attempt.
bash mvnw -B -ntp -U -Dstyle.color=never --settings "$work_dir/settings.xml" verify
