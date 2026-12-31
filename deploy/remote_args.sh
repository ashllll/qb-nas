#!/usr/bin/env bash
# SSH joins its remote arguments with spaces. Quote each value for the login shell.
remote_bash() {
  local value quote="'"
  printf 'bash -s --'
  for value in "$@"; do
    printf " '"
    while [[ "$value" == *"$quote"* ]]; do
      printf '%s' "${value%%"$quote"*}" "'\\''"
      value=${value#*"$quote"}
    done
    printf "%s'" "$value"
  done
}
