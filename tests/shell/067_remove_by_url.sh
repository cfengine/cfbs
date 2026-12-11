set -e
set -x
cd tests/
mkdir -p ./tmp/
cd ./tmp/
touch cfbs.json && rm cfbs.json
rm -rf .git

module() {
    printf '{"name": "%s", "description": "x", "url": "%s", "commit": "09e07dda690f5806d5f17be8e71d9fdcc51bbdf1", %s "added_by": "cfbs add", "steps": ["copy ./x.cf services/x.cf"]}' "$1" "$2" "$3"
}
cat > cfbs.json.orig <<EOT
{
  "name": "Example project",
  "description": "Example description",
  "type": "policy-set",
  "build": [
    $(module archive https://cdn.jsdelivr.net/gh/org/repo@1.0/modules.tar.gz),
    $(module repo https://cdn.jsdelivr.net/gh/org/repo '"branch": "main",'),
    $(module ssh git@github.com:org/other.git)
  ]
}
EOT

check_remove() { # URL, the module expected to be removed
    cp cfbs.json.orig cfbs.json
    cfbs --non-interactive remove "$1"
    if grep "\"name\": \"$2\"" cfbs.json; then exit 1; fi
    test "$(grep -c '"name": "[a-z]*"' cfbs.json)" = 2
}
check_remove https://cdn.jsdelivr.net/gh/org/repo@1.0/modules.tar.gz archive
check_remove https://cdn.jsdelivr.net/gh/org/repo repo
check_remove https://cdn.jsdelivr.net/gh/org/repo.git@main repo
check_remove https://github.com/org/other ssh
check_remove ssh://git@github.com/org/other.git ssh

cp cfbs.json.orig cfbs.json
! ( cfbs --non-interactive remove https://cdn.jsdelivr.net/gh/org/repo@other-branch > output.log 2>&1 )
grep -F "Could not find module with URL" output.log
! ( cfbs --non-interactive remove git@github.com:org/nope > output.log 2>&1 )
grep -F "Could not find module with URL 'git@github.com:org/nope'" output.log
