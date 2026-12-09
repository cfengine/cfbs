set -e
set -x
cd tests/
mkdir -p ./tmp/
cd ./tmp/
touch cfbs.json && rm cfbs.json
rm -rf .git

cfbs --non-interactive init --masterfiles=no

# Mistyped / unsupported URLs are reported as such, not as missing modules:
for url in git@github.com/cfengine/modules github.com:cfengine/modules http://github.com/cfengine/modules; do
    ! ( cfbs --non-interactive add "$url" > output.log 2>&1 )
    grep -F "Error: '$url' is not a supported URL" output.log
done

! ( cfbs --non-interactive add masterfiles git@github.com:cfengine/modules.git > output.log 2>&1 )
grep -F "A URL must be the first argument to 'cfbs add'" output.log

! ( cfbs --non-interactive add git@github.com:cfengine/modules.zip > output.log 2>&1 )
grep -F "Archives can only be added from HTTPS URLs" output.log

! ( cfbs --non-interactive add git@github.com:cfengine/modules@ > output.log 2>&1 )
grep -F "Missing commit or branch after '@'" output.log

! ( cfbs --non-interactive add "https://github.com/cfengine/modules@main@main" > output.log 2>&1 )
grep -F "Cannot specify more than one commit or branch" output.log

# Nothing was added:
grep '"build": \[\]' cfbs.json

# A path is not taken for a URL, even if it contains `:`:
mkdir -p a:b
echo 'bundle agent q {}' > a:b/q.cf
cfbs --non-interactive add a:b/q.cf
grep -F '"name": "./a:b/q.cf"' cfbs.json
rm -rf a:b
