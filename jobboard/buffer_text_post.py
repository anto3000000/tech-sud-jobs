#!/usr/bin/env python3
"""
jobboard/buffer_text_post.py — publie un post texte (sans image) sur la page
LinkedIn sudtechjobs via l'API Buffer. Utilisé par la tâche planifiée
mensuelle du baromètre (post court rédigé par Claude à partir de
sudtechjobs.com/barometre/).

Clé lue dans l'env (BUFFER_API_KEY) ou, à défaut, dans
jobboard/.env.buffer.local (gitignoré). Channel = page LinkedIn sudtechjobs,
surchargeable via BUFFER_CHANNEL_ID.

Usage :
  python3 jobboard/buffer_text_post.py --text-file post.txt --dry-run   # vérifie sans publier
  python3 jobboard/buffer_text_post.py --text-file post.txt             # publie maintenant
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env.buffer.local"
LINKEDIN_PAGE_CHANNEL_ID = "6aad535bea19ca0bde799ff8"  # sudtechjobs (service linkedin, type page)
MAX_CHARS = 3000  # limite LinkedIn

API_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; sudtechjobs-linkedin/1.0; +https://sudtechjobs.com)",
    "Accept": "application/json",
}


def load_token():
    token = os.environ.get("BUFFER_API_KEY", "")
    if not token and ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            if line.startswith("BUFFER_API_KEY="):
                token = line.split("=", 1)[1].strip().strip('"').strip("'")
    return token


def buffer_graphql(query, token):
    body = json.dumps({"query": query, "variables": {}}).encode()
    req = urllib.request.Request(
        "https://api.buffer.com", data=body, method="POST",
        headers={**API_HEADERS, "Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--text-file", required=True, help="fichier contenant le texte du post")
    ap.add_argument("--dry-run", action="store_true", help="affiche le post sans le publier")
    args = ap.parse_args()

    text = Path(args.text_file).read_text().strip()
    if not text:
        print("buffer_text_post: texte vide — abandon.", file=sys.stderr)
        return 1
    if len(text) > MAX_CHARS:
        print(f"buffer_text_post: {len(text)} caractères > {MAX_CHARS} — abandon.", file=sys.stderr)
        return 1

    channel_id = os.environ.get("BUFFER_CHANNEL_ID", LINKEDIN_PAGE_CHANNEL_ID)
    if args.dry_run:
        print(f"[dry-run] {len(text)} caractères -> channel {channel_id}\n\n{text}")
        return 0

    token = load_token()
    if not token:
        print("buffer_text_post: BUFFER_API_KEY introuvable (env ou .env.buffer.local).", file=sys.stderr)
        return 1

    # Même forme littérale que linkedin_post.cmd_publish ; json.dumps sert
    # d'échappeur de chaîne GraphQL.
    mutation = """
    mutation CreatePost {
      createPost(input: {
        text: %s
        channelId: %s
        schedulingType: automatic
        mode: shareNow
      }) {
        ... on PostActionSuccess { post { id } }
        ... on MutationError { message }
      }
    }""" % (json.dumps(text), json.dumps(channel_id))
    try:
        result = buffer_graphql(mutation, token)
    except urllib.error.HTTPError as e:
        print(f"buffer_text_post: échec Buffer ({e.code} {e.reason}): {e.read()[:400]}", file=sys.stderr)
        return 1

    if result.get("errors"):
        print(f"buffer_text_post: erreur GraphQL: {json.dumps(result['errors'])[:400]}", file=sys.stderr)
        return 1
    payload = (result.get("data") or {}).get("createPost") or {}
    if payload.get("message"):
        print(f"buffer_text_post: Buffer a refusé le post: {payload['message']}", file=sys.stderr)
        return 1
    print(f"buffer_text_post: publié sur LinkedIn via Buffer (post {payload.get('post', {}).get('id')}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
