import base64
import json
import subprocess

from gh_fakes import FakeGh

from devtool.owner_gate_setup import ENVIRONMENT, SERVICE, main

ITEM = 'keychain: "/Users/o/Library/Keychains/login.keychain-db"\n    "acct"<blob>="123456"\n'
KEY = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"


class Keychain:
    """`subprocess.run` as `security` is called: the item's attributes, then its secret."""

    def __init__(self, found=True, allowed=True):
        self.found, self.allowed = found, allowed
        self.calls = []

    def __call__(self, args, **kwargs):
        assert kwargs == {"capture_output": True, "text": True}
        self.calls.append(args)
        if not self.found:
            return subprocess.CompletedProcess(
                args, 44, "", "The specified item could not be found"
            )
        if "-w" not in args:
            return subprocess.CompletedProcess(args, 0, ITEM, "")
        if not self.allowed:
            return subprocess.CompletedProcess(args, 128, "", "User interaction is not allowed.")
        # Stored base64, as the instructions say, so the key's newlines survive.
        stored = base64.b64encode(KEY.encode()).decode()
        return subprocess.CompletedProcess(args, 0, stored + "\n", "")


def setup(gh, keychain, policies=""):
    replies = {
        "api repos/o/r --jq .default_branch": "main\n",
        f"api --paginate repos/o/r/environments/{ENVIRONMENT}/deployment-branch-policies": policies,
        "api -X PUT": "{}",
        "api -X POST": "{}",
        "secret set": "",
    }
    gh.outputs = replies
    return main(["--repo", "o/r"], subprocess_run=gh, security=keychain)


def test_it_makes_the_environment_limited_to_the_default_branch_with_both_secrets(capsys):
    gh, keychain = FakeGh(), Keychain()

    code = setup(gh, keychain, policies="")

    environment = f"repos/o/r/environments/{ENVIRONMENT}"
    assert code == 0
    assert [c[1:] for c in gh.calls] == [
        ["api", "repos/o/r", "--jq", ".default_branch"],
        ["api", "-X", "PUT", environment, "--input", "-"],
        [
            "api",
            "--paginate",
            f"{environment}/deployment-branch-policies",
            "--jq",
            ".branch_policies[].name",
        ],
        ["api", "-X", "POST", f"{environment}/deployment-branch-policies", "--input", "-"],
        ["secret", "set", "OWNER_GATE_APP_ID", "--env", ENVIRONMENT, "--repo", "o/r"],
        ["secret", "set", "OWNER_GATE_APP_KEY", "--env", ENVIRONMENT, "--repo", "o/r"],
    ]
    inputs = [o["input"] for o in gh.options]
    assert json.loads(inputs[1]) == {
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}
    }
    assert json.loads(inputs[3]) == {"name": "main", "type": "branch"}
    assert inputs[4:] == ["123456", KEY]
    assert capsys.readouterr().out == (
        f"Environment {ENVIRONMENT} on o/r: deployments only from main, with OWNER_GATE_APP_ID "
        "and OWNER_GATE_APP_KEY.\n"
        "Install the owner-gate app on o/r too, if it isn't already.\n"
    )


def test_the_id_and_key_are_read_from_the_keychain_item_and_its_password():
    gh, keychain = FakeGh(), Keychain()

    setup(gh, keychain, policies="")

    assert keychain.calls == [
        ["security", "find-generic-password", "-s", SERVICE],
        ["security", "find-generic-password", "-s", SERVICE, "-w"],
    ]
    assert [o["input"] for o in gh.options][-2:] == ["123456", KEY]


def test_a_default_branch_policy_already_there_is_kept():
    gh, keychain = FakeGh(), Keychain()

    code = setup(gh, keychain, policies="main\n")

    assert code == 0
    assert [c[1:3] for c in gh.calls] == [
        ["api", "repos/o/r"],
        ["api", "-X"],
        ["api", "--paginate"],
        ["secret", "set"],
        ["secret", "set"],
    ]


def test_any_other_branch_policy_is_named_so_it_can_be_removed(capsys):
    gh, keychain = FakeGh(), Keychain()
    other = "main\nrelease/*\n"

    code = setup(gh, keychain, policies=other)

    assert code == 1
    assert capsys.readouterr().out == (
        f"Environment {ENVIRONMENT} on o/r also lets release/* deploy, so a run from there "
        f"could use the app's key. Remove it under Settings → Environments → {ENVIRONMENT}, "
        "then run this again.\n"
    )


def test_without_the_keychain_item_nothing_is_changed_and_it_says_how_to_store_the_key(capsys):
    gh, keychain = FakeGh(), Keychain(found=False)

    code = setup(gh, keychain)

    assert code == 1
    assert gh.calls == []
    assert capsys.readouterr().out == (
        f"No keychain item {SERVICE}. Store the app's key once, so that every read asks you:\n"
        f'  security add-generic-password -U -s {SERVICE} -a <app-id> -T "" '
        '-w "$(base64 -i key.pem)"\n'
        "then delete key.pem.\n"
    )


def test_a_refused_keychain_read_changes_nothing_and_says_so(capsys):
    gh, keychain = FakeGh(), Keychain(allowed=False)

    code = setup(gh, keychain)

    assert code == 1
    assert gh.calls == []
    assert capsys.readouterr().out == (
        f"Couldn't read the key from {SERVICE}: User interaction is not allowed.\n"
        "Run this yourself, and allow the keychain's prompt.\n"
    )


def test_two_other_branch_policies_are_both_named(capsys):
    gh, keychain = FakeGh(), Keychain()
    others = "dev\nrelease/*\n"

    setup(gh, keychain, policies=others)

    assert capsys.readouterr().out == (
        f"Environment {ENVIRONMENT} on o/r also lets dev, release/* deploy, so a run from there "
        f"could use the app's key. Remove them under Settings → Environments → {ENVIRONMENT}, "
        "then run this again.\n"
    )
    assert not any(c[1] == "secret" for c in gh.calls)
