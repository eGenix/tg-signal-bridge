# Signal setup

The bridge posts to Signal from its own Signal account. `signal-cli` is registered as the primary device of that account, so no phone needs to stay online. You need:

- a dedicated phone number, which goes into `[signal] account` in the config file
- the group ID of each Signal group to bridge, which goes into the group pairs

## Get a dedicated number

Use a number which is not registered with Signal by anyone else, e.g. a prepaid SIM or a landline. It must be able to receive an SMS or a voice call for the verification.

Registering a number with `signal-cli` logs out any Signal app registered on it, so never use your personal number. Keep the number afterwards: you need it to register again, e.g. after losing the `docker/state/signal-data` directory.

## Set the account in the config

Write the number in international format into the config file:

```bash
just tgsb config set-account +4915112345678
```

```text
Signal account set to +4915112345678
Restart the bridge to apply the change (just restart).
```

The bridge is not running yet, so there is nothing to restart.

## Start `signal-cli`

The registration commands talk to the `signal-cli` service. Start it on its own, since the bridge cannot run without a registered account:

```bash
just signal-start
```

The command waits until `signal-cli` is healthy. Without it, the commands below fail with "cannot connect to signal-cli at signal-cli:7583".

## Register the account

Request a verification code by SMS:

```bash
just tgsb signal register +4915112345678
```

Signal usually asks for a captcha first. The command then prints instructions:

```text
Signal requires a captcha for the registration:
1. Open https://signalcaptchas.org/registration/generate.html in a browser and solve the captcha.
2. The page then shows an 'Open Signal' link starting with 'signalcaptcha://'; copy its link address.
3. Within a few minutes, run: just tgsb signal register +4915112345678 --captcha 'signalcaptcha://...'
```

1. Open [signalcaptchas.org/registration/generate.html](https://signalcaptchas.org/registration/generate.html) in a browser and solve the captcha.
2. Right-click the **Open Signal** link and copy the link address. It starts with `signalcaptcha://` and is quite long.
3. Run the command again with the token in single quotes, within a few minutes, since the token expires quickly. Alternatively pass `--captcha -` and paste the token on stdin:

    ```bash
    just tgsb signal register +4915112345678 --captcha 'signalcaptcha://signal-hcaptcha.5fad97ac-7d06-4e44-b18a-b950b20148ff.registration.P1_eyJ0eXAiOiJKV1Qi...'
    ```

    ```text
    Verification code requested via SMS.
    Next: just tgsb signal verify +4915112345678 CODE
    ```

For a number without SMS, add `--voice` to get the code by voice call. Signal may only allow a voice call after an SMS attempt; in that case request an SMS first and retry with `--voice` after a minute.

## Verify the code

```bash
just tgsb signal verify +4915112345678 123-456
```

```text
Account +4915112345678 registered.
Next: set a PIN (`just tgsb signal set-pin`) and a profile name (`just tgsb signal set-profile --name NAME`).
```

Use `-` instead of the code to read it from stdin.

A new number needs no PIN here. A PIN only comes into play if the number still has a registration lock from an earlier registration, e.g. if you register the bridge again after losing its data. Signal then rejects the code without the PIN of that lock, and the command asks for it without echo and sends the code again:

```text
The number has a registration lock from an earlier registration; enter the PIN set back then.
Signal PIN:
Account +4915112345678 registered.
The registration lock with your PIN stays in place.
Next: set a profile name (`just tgsb signal set-profile --name NAME`).
```

In that case, the account keeps its PIN and you can skip `set-pin` below. If you lost the PIN, the lock expires 7 days after the number was last active on Signal.

## Set a PIN and the profile name

The PIN enables the registration lock, which keeps others from registering the number, e.g. after the number got reassigned:

```bash
just tgsb signal set-pin
```

The command prompts for the PIN twice. Store it in your password manager.

The profile name is what Signal group members see as sender of all forwarded messages:

```bash
just tgsb signal set-profile --name "Family Bridge"
```

Check the result:

```bash
just tgsb signal status
```

```text
signal-cli 0.14.11 at signal-cli:7583
Account +4915112345678: registered
```

## Start the stack

`signal-cli` only receives messages, including group invitations, while the bridge is connected. Start the stack now:

```bash
just run
```

## Add the account to the Signal group

A member of the Signal group adds the bridge account:

1. Save the bridge's number as a contact in the Signal app, so it can be found.
2. Open the group, then **Group settings** → **Add members** and choose the bridge contact.

If only admins may add members, an admin has to do this.

The bridge account does not need to be an admin of the Signal group. It sends messages, reactions and deletions of its own messages, which every member may do. The exception: if the group allows only admins to send messages (**Group settings** → **Send messages** → **Only admins**), make the bridge account an admin, otherwise it cannot post the messages from Telegram to the group.

Alternatively, the bridge account joins via the group's invite link:

```bash
just tgsb signal join 'https://signal.group/#CjQKIExAMPLEexampleEXAMPLEexample'
```

If the group requires admin approval for new members, the command reports that the join was requested, and an admin has to approve it.

Remember to tell the group members about the bridge first, see the [privacy notice](../index.md#privacy-notice).

## Find the group ID

```bash
just tgsb signal groups
```

```text
                          Signal groups
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━┓
┃ Group ID                                     ┃ Name   ┃ Members ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━┩
│ QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= │ Family │       6 │
└──────────────────────────────────────────────┴────────┴─────────┘
```

Note the group ID. If the group is missing, wait a moment for `signal-cli` to process the invitation and run the command again.

Next: [Configuration](configuration.md).
