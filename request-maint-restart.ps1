# Ask for a restart of the maintenance relay and return at once.
# The restart runs in a separate scheduled task, so the caller (a session of the maintenance relay) is cut off
# about 3 s later. Send the user a short note BEFORE running this; the next message resumes the session.
Start-ScheduledTask -TaskName ClaudeRelayMaintRestart
"restart requested; this session will be cut in a few seconds"
