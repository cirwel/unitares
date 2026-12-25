defmodule UnitaresLeasePlane.GovernedEffect.SpawnProfiles do
  @moduledoc """
  The launch profiles a governed `agent_spawn` may name.

  `UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES` holds profile names separated by
  `,`. Unset, the list is the one profile the in-repo producer sends
  (`dialectic.reviewer`). Set, it is exactly the names it contains, so a value
  that is empty or holds only separators lists nothing and every profile spawn
  is refused with `:spawn_profile_not_allowed`.

  The list governs profile payloads only. A payload without `profile` is the
  raw spawn form, which the orchestrator's own raw-spawn setting governs.
  """

  require Logger

  @env_var "UNITARES_GOVERNED_EFFECT_SPAWN_PROFILES"
  @default ["dialectic.reviewer"]

  # The orchestrator's own rule for a profile name (AgentOrchestrator.Profiles.Schema).
  # An entry it could never register is dropped here rather than kept as a
  # name nothing can match.
  @name_re ~r/\A[a-z0-9][a-z0-9_.-]{0,63}\z/

  @doc "The list used when the variable is unset."
  def default, do: @default

  @doc """
  Turn the variable's value into the list of names. `nil` (unset) is the
  default list. Any other value means exactly the valid names in it: entries
  are trimmed, empty ones are skipped, and one that is not a profile name is
  dropped with a warning, so a bad entry never widens the list.
  """
  def parse(nil), do: @default

  def parse(raw) when is_binary(raw) do
    raw
    |> String.split(",")
    |> Enum.map(&String.trim/1)
    |> Enum.reject(&(&1 == ""))
    |> Enum.flat_map(fn name ->
      if Regex.match?(@name_re, name) do
        [name]
      else
        Logger.warning(
          "lease_plane agent_spawn: ignoring entry #{inspect(name)} in #{@env_var} " <>
            "(not a launch profile name)"
        )

        []
      end
    end)
    |> Enum.uniq()
  end

  @doc """
  The warning to log at boot when `agent_spawn` execution is switched on and
  the list is empty, as a list of zero or one messages.
  """
  def boot_warnings(true, []) do
    [
      "lease_plane: agent_spawn execution is switched on but #{@env_var} lists no " <>
        "launch profile; every profile spawn will be refused with spawn_profile_not_allowed"
    ]
  end

  def boot_warnings(_enabled?, _profiles), do: []

  @doc "Whether a new profile spawn may name `profile`."
  def allowed?(profile) when is_binary(profile), do: profile in configured()
  def allowed?(_), do: false

  # App env is written at boot. A missing key (the plane was not booted
  # through Application.start_full/0) reads as the unset default; a value that
  # is not a list of names allows nothing.
  defp configured do
    case Application.fetch_env(:lease_plane, :governed_effect_spawn_profiles) do
      :error -> @default
      {:ok, names} when is_list(names) -> Enum.filter(names, &is_binary/1)
      {:ok, _} -> []
    end
  end
end
