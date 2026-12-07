#!/bin/sh
# Send finished ebooks from the downloads folder to another machine, e.g. a Calibre inbox, and remove them here.
# Off unless .env sets BOOKS_PUSH_TARGET (user@host: , an rsync target; pair it with an rrsync -wo key there).
# BOOKS_PUSH_KEY (SSH key), BOOKS_PUSH_KNOWN_HOSTS (pinned host key), BOOKS_PUSH_DIR (~/Downloads/books).
# Only .epub .mobi .azw3 .azw .pdf .cbz under 300 MB, untouched for 2 minutes (a download still being written stays).
cd "$(dirname "$0")/.." || exit 1
get() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -n 1 | tr -d "\"'"; }
TARGET=$(get BOOKS_PUSH_TARGET); [ -n "$TARGET" ] || exit 0
KEY=$(get BOOKS_PUSH_KEY); KH=$(get BOOKS_PUSH_KNOWN_HOSTS); SRC=$(get BOOKS_PUSH_DIR)
KEY=${KEY:-$HOME/.ssh/id_ed25519}; SRC=${SRC:-$HOME/Downloads/books}
KEY=$(echo "$KEY" | sed "s#^~#$HOME#"); KH=$(echo "$KH" | sed "s#^~#$HOME#"); SRC=$(echo "$SRC" | sed "s#^~#$HOME#")
[ -d "$SRC" ] || exit 0
LIST=$(mktemp); trap 'rm -f "$LIST"' EXIT
(cd "$SRC" && find . -type f -mmin +2 -size -300M \( -iname '*.epub' -o -iname '*.mobi' -o -iname '*.azw3' \
  -o -iname '*.azw' -o -iname '*.pdf' -o -iname '*.cbz' \) ! -name '.*') > "$LIST"
[ -s "$LIST" ] || exit 0
rsync -rt --remove-source-files --files-from="$LIST" --chmod=F644 -e "ssh -i $KEY -o IdentitiesOnly=yes \
  -o BatchMode=yes -o StrictHostKeyChecking=yes ${KH:+-o UserKnownHostsFile=$KH}" "$SRC/" "$TARGET" \
  && echo "$(date '+%F %T') books-push: sent $(wc -l < "$LIST") file(s) to $TARGET"
find "$SRC" -mindepth 1 -type d -empty -delete 2>/dev/null
