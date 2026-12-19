# Switch OmniChat to Sandbox Pool

Prepare the matching OmniChat build and the Sandbox Pool service from their
reviewed revisions. Keep the existing app on its old build until the
maintenance window. The two launchers must never serve jobs at the same time.

## Prepare

- Keep the previous OmniChat revision and runtime settings, the matching
  launcher build, unit and settings, and a backup of the chat database
  together with its attachment directory. The new app uses the existing
  chat and attachment database.
- Prepare the root-owned pool build, pinned runtime and images, the
  `sandbox-pool` account with its own subordinate IDs, the dedicated
  unit and the actual OmniChat app UID. Follow the
  [Sandbox Pool service guide](https://github.com/Bobcat/sandbox-pool/blob/main/docs/local-pool.md).
- Keep the existing loopback bind and `--no-proxy-headers`. Retain the
  app's Python, Bash and CSV settings. Prepare a local transcription
  configuration with the Python pilot off and no public origin for the
  separate MP3 upload check.

## Switch and verify

1. Stop OmniChat. Drain and stop the old launcher. Verify that its job
   cgroups are empty. Keep the old start configuration disabled while
   Sandbox Pool is active.
2. Start Sandbox Pool. Run both live smoke modes in the service guide
   as the configured app account. Record the CSV execution time and the
   cleanup times for timeout, output cap and memory stop.
3. Start the new OmniChat at `127.0.0.1:8016`. Upload a fixture CSV,
   use Python to answer a question about it, run Bash with a deliberate
   nonzero exit and stderr, and create and download a verified CSV.
   Stop an active reply and verify the next sandbox job succeeds.
   Confirm that the public route offers no sandbox tools or uploads.
4. Run the separate local MP3 check with transcription enabled. Upload
   the sample, confirm it is accepted, and verify that transcription
   remains disabled when the Python pilot is restored. Restore the normal
   app settings after this check.

## Roll back

Stop OmniChat and Sandbox Pool. Confirm that the pool has cleared its
job cgroups before restarting the old launcher. Start the previous app
revision with its matching launcher and config. Verify a Python tool call
and a CSV upload. For an installation using transcription, verify an MP3
upload as well. If a database restore is needed, restore the database
and its attachment directory together.
The previous UI can leave the status blank for a tool call saved as `waiting`.

After a successful switch and rollback check, stop and disable the old
launcher before the final startup of Sandbox Pool and OmniChat. Retire
the old socket and installation only after verifying the final setup.
