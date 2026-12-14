set -euo pipefail
command_script="$(pwd)/outputs/maven-verify-command.sh"
fixture=$(mktemp -d)
trap 'rm -f "$fixture/mvnw" "$fixture/count"; rmdir "$fixture"' EXIT

cat > "$fixture/mvnw" <<'MOCK'
set -eu
count=$(cat count)
count=$((count + 1))
printf '%s' "$count" > count
[ "$1" = '-B' ] && [ "$2" = '-ntp' ] && [ "$3" = '-U' ] && [ "$4" = '-Dstyle.color=never' ] || exit 99
if [ "$count" -eq 1 ]; then
  [ "$#" -eq 5 ] && [ "$5" = verify ] || exit 99
else
  [ "$count" -eq 2 ] && [ "$#" -eq 7 ] && [ "$5" = '--settings' ] && [ "$7" = verify ] || exit 99
  grep -q '<mirrorOf>central</mirrorOf>' "$6" || exit 99
  grep -q 'https://maven-central.storage-download.googleapis.com/maven2/' "$6" || exit 99
fi
case "$scenario" in
  immediate) exit 0 ;;
  fallback|mirror_failure)
    if [ "$count" -eq 1 ]; then
      echo '[ERROR] Could not transfer artifact example:lib:pom:1 from/to central (https://repo.maven.apache.org/maven2): status code: 429, reason phrase: Too Many Requests (429)'
      exit 42
    fi
    if [ "$scenario" = fallback ]; then exit 0; fi
    exit 43 ;;
  compile_failure) echo '[ERROR] COMPILATION ERROR'; exit 44 ;;
  test_failure) echo '[ERROR] There are test failures.'; exit 45 ;;
  missing_artifact) echo '[ERROR] Could not find artifact example:lib:pom:1 in central'; exit 46 ;;
  other_repository) echo '[ERROR] Could not transfer artifact example:lib:pom:1 from/to private (https://example.test): status code: 429'; exit 47 ;;
  *) exit 99 ;;
esac
MOCK

for scenario in immediate fallback mirror_failure compile_failure test_failure missing_artifact other_repository; do
  export scenario
  printf '0' > "$fixture/count"
  result=0
  (cd "$fixture" && bash "$command_script") || result=$?
  case "$scenario" in
    immediate) expected_status=0; expected_count=1 ;;
    fallback) expected_status=0; expected_count=2 ;;
    mirror_failure) expected_status=43; expected_count=2 ;;
    compile_failure) expected_status=44; expected_count=1 ;;
    test_failure) expected_status=45; expected_count=1 ;;
    missing_artifact) expected_status=46; expected_count=1 ;;
    other_repository) expected_status=47; expected_count=1 ;;
    *) exit 99 ;;
  esac
  [ "$result" -eq "$expected_status" ] && [ "$(cat "$fixture/count")" -eq "$expected_count" ] || exit 1
  printf 'Maven verify: %s passed\n' "$scenario"
done
