"""The record and error format of SSH workspace calls."""

# Each script prints one record per line: base64 fields split by tabs, so any
# name survives. Sizes and dates come from GNU stat, else BSD stat (macOS).
_STAT = r"""
meta() {
  if _ms=$(stat -c '%Y %s' -- "$1" 2>/dev/null); then printf '%s' "$_ms";
  elif _ms=$(stat -f '%m %z' -- "$1" 2>/dev/null); then printf '%s' "$_ms";
  else printf '0 0'; fi
}
rec() {
  # $2 = l: a link shown as itself, not where it leads. $3: where a link
  # leads, sent along so a link to a secret stays out.
  _rt=${3:-}
  if [ "$2" != l ] && [ -d "$1" ]; then kind=d; else kind=f; fi
  set -- "$1" "$kind" $(meta "$1")
  if [ -n "$_rt" ]; then
    printf '%s\t%s\t%s\t%s\t%s\n' "$(printf '%s' "$1" | base64 | tr -d '\r\n')" "$2" "$3" "$4" \
      "$(printf '%s' "$_rt" | base64 | tr -d '\r\n')"
  else
    printf '%s\t%s\t%s\t%s\n' "$(printf '%s' "$1" | base64 | tr -d '\r\n')" "$2" "$3" "$4"
  fi
}
"""
_ERROR = "__CONDUIT_FS_ERROR__:"
