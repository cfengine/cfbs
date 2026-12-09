set -e
set -x
cd tests/
mkdir -p ./tmp/
cd ./tmp/
touch cfbs.json && rm cfbs.json
rm -rf .git ssh-test
export CFBS_GLOBAL_DIR="$PWD/ssh-test/global"

# A repository served over "SSH" by a fake ssh, which runs the git command locally:
mkdir -p ssh-test/src
printf '#!/bin/sh\nfor last; do :; done\nexec sh -c "$last"\n' > ssh-test/fake-ssh
chmod +x ssh-test/fake-ssh
export GIT_SSH_COMMAND="$PWD/ssh-test/fake-ssh"
(
    cd ssh-test/src
    git init -q
    git checkout -q -b main
    echo '{"name": "test", "type": "module", "provides": {"hello": {"description": "Hello", "steps": ["copy ./hello.cf services/hello.cf"]}}}' > cfbs.json
    echo 'bundle agent hello {}' > hello.cf
    git add -A
    git -c user.name=cfbs -c user.email=cfbs@example.com commit -q -m init
    git branch feature
    git clone -q --bare . ../repo.git
)
REPO="$PWD/ssh-test/repo.git"

cfbs --non-interactive init --masterfiles=no
cfbs --non-interactive add "git@localhost:$REPO@feature" hello
grep -F "\"url\": \"git@localhost:$REPO\"" cfbs.json
grep '"branch": "feature"' cfbs.json

cfbs build
grep hello out/masterfiles/services/hello.cf
rm -rf out "$CFBS_GLOBAL_DIR"
cfbs build
grep hello out/masterfiles/services/hello.cf

cfbs --non-interactive remove "ssh://git@localhost${REPO%.git}"
if grep '"name": "hello"' cfbs.json; then exit 1; fi

! ( cfbs --non-interactive add "git@localhost:$PWD/ssh-test/nonexistent.git" > output.log 2>&1 )
grep -F "Failed to access repository" output.log
rm -rf ssh-test
