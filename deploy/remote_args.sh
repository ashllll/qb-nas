#!/usr/bin/env bash
# SSH joins its remote arguments with spaces. Quote each value for the login shell.
remote_quote() {
  local value=$1 quote="'"
  printf "'"
  while [[ "$value" == *"$quote"* ]]; do
    printf '%s' "${value%%"$quote"*}" "'\\''"
    value=${value#*"$quote"}
  done
  printf "%s'" "$value"
}

remote_bash() {
  local value
  printf 'bash -s --'
  for value in "$@"; do
    printf ' '
    remote_quote "$value"
  done
}
