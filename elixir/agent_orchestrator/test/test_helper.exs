ExUnit.start()

# The application reads AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN from the shell at
# boot. A developer shell that has it set would make every test that starts a
# write-capable profile with the shared bearer fail with 403. Tests that need a
# write token set their own.
Application.delete_env(:agent_orchestrator, :write_bearer_token)
