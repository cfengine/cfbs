set -e
set -x
cd tests/
mkdir -p ./tmp/
cd ./tmp/
touch cfbs.json && rm cfbs.json
rm -rf .git

cat > cfbs.json <<EOT
{
  "name": "Example project",
  "description": "Example description",
  "type": "policy-set",
  "build": [
    {
      "name": "archive",
      "description": "x",
      "url": "https://cdn.jsdelivr.net/gh/org/repo@1.0/modules.tar.gz",
      "commit": "09e07dda690f5806d5f17be8e71d9fdcc51bbdf1",
      "added_by": "cfbs add",
      "steps": ["copy ./x.cf services/x.cf"]
    }
  ]
}
EOT
cp cfbs.json cfbs.json.orig

# Modules added from archive URLs have no branch to update from, so they are skipped:
cfbs --non-interactive update archive > output.log 2>&1
grep -F "Module 'archive' was added from an archive URL, which can't be updated" output.log
diff cfbs.json cfbs.json.orig
