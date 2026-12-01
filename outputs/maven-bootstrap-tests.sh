set -eu
unset MVNW_REPOURL
for scenario in immediate fallback transient permanent; do
  state_file=$(mktemp)
  export GITHUB_ENV
  GITHUB_ENV=$(mktemp)
  printf '0' > "$state_file"
  bash() {
    local wrapper_script=$1 version_option=$2
    [ "$wrapper_script" = 'mvnw' ] && [ "$version_option" = '-v' ] && [ "$MVNW_VERBOSE" = 'true' ] || return 99
    count=$(cat "$state_file")
    count=$((count + 1))
    printf '%s' "$count" > "$state_file"
    expected_repository=https://repo.maven.apache.org/maven2
    if [ "$count" -gt 1 ]; then expected_repository=https://maven-central.storage-download.googleapis.com/maven2; fi
    [ "$MVNW_REPOURL" = "$expected_repository" ] || exit 99
    case "$scenario" in
      immediate) return 0 ;;
      fallback) [ "$count" -ge 2 ] ;;
      transient) [ "$count" -ge 3 ] ;;
      permanent) return 1 ;;
      *) return 99 ;;
    esac
  }
  sleep() { local seconds=$1; [ "$seconds" -eq "$(( $(cat "$state_file") * 10 ))" ] || exit 99; }
  result=0
  ( . ./outputs/maven-bootstrap-command.sh ) || result=$?
  count=$(cat "$state_file")
  rm "$state_file"
  case "$scenario" in
    immediate) { [ "$result" -eq 0 ] && [ "$count" -eq 1 ]; } || exit 1 ;;
    fallback) { [ "$result" -eq 0 ] && [ "$count" -eq 2 ]; } || exit 1 ;;
    transient) { [ "$result" -eq 0 ] && [ "$count" -eq 3 ]; } || exit 1 ;;
    permanent) { [ "$result" -ne 0 ] && [ "$count" -eq 3 ]; } || exit 1 ;;
    *) exit 1 ;;
  esac
  if [ "$scenario" = permanent ]; then
    [ ! -s "$GITHUB_ENV" ] || exit 1
  else
    expected_repository=https://repo.maven.apache.org/maven2
    if [ "$count" -gt 1 ]; then expected_repository=https://maven-central.storage-download.googleapis.com/maven2; fi
    [ "$(cat "$GITHUB_ENV")" = "MVNW_REPOURL=$expected_repository" ] || exit 1
  fi
  rm "$GITHUB_ENV"
  printf 'Maven bootstrap: %s passed\n' "$scenario"
done
