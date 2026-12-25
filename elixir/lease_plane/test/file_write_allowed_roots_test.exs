defmodule UnitaresLeasePlane.FileWriteAllowedRootsTest do
  @moduledoc """
  A file_write may only land under a directory the operator listed in
  `UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS`. These tests pin the default
  (nothing listed, nothing written), the directory boundary, links that leave
  a listed directory, and how the list is parsed.
  """
  use ExUnit.Case, async: false

  alias UnitaresLeasePlane.{Canonicalize, FileWriteExecutor}

  setup do
    previous = Application.get_env(:lease_plane, :file_write_allowed_roots)

    on_exit(fn ->
      case previous do
        nil -> Application.delete_env(:lease_plane, :file_write_allowed_roots)
        roots -> Application.put_env(:lease_plane, :file_write_allowed_roots, roots)
      end
    end)

    :ok
  end

  defp surface(path) do
    {:ok, canonical} = Canonicalize.canonicalize("file://" <> path)
    canonical
  end

  defp resolve(path),
    do: FileWriteExecutor.resolved_target_surface(%{"path" => path}, [%{surface: surface(path)}])

  defp allow(dirs),
    do:
      Application.put_env(
        :lease_plane,
        :file_write_allowed_roots,
        FileWriteExecutor.parse_roots(Enum.join(dirs, ":"))
      )

  @tag :tmp_dir
  test "with no roots configured every path is refused", %{tmp_dir: dir} do
    Application.delete_env(:lease_plane, :file_write_allowed_roots)
    assert {:error, :path_outside_allowed_roots} = resolve(Path.join(dir, "a.json"))

    Application.put_env(:lease_plane, :file_write_allowed_roots, [])
    assert {:error, :path_outside_allowed_roots} = resolve(Path.join(dir, "a.json"))
  end

  @tag :tmp_dir
  test "a path under a listed root is accepted, existing or not", %{tmp_dir: dir} do
    allow([dir])
    existing = Path.join(dir, "a.json")
    File.write!(existing, "x")

    assert {:ok, _} = resolve(existing)
    assert {:ok, _} = resolve(Path.join(dir, "new/b.json"))
  end

  @tag :tmp_dir
  test "a sibling directory that only shares the root's name prefix is refused", %{tmp_dir: dir} do
    root = Path.join(dir, "state")
    sibling = Path.join(dir, "state-other")
    File.mkdir_p!(root)
    File.mkdir_p!(sibling)
    allow([root])

    assert {:ok, _} = resolve(Path.join(root, "a.json"))
    assert {:error, :path_outside_allowed_roots} = resolve(Path.join(sibling, "a.json"))
    assert {:error, :path_outside_allowed_roots} = resolve(root)
  end

  @tag :tmp_dir
  test "a link inside a root that points outside it is refused", %{tmp_dir: dir} do
    root = Path.join(dir, "state")
    outside = Path.join(dir, "outside")
    File.mkdir_p!(root)
    File.mkdir_p!(outside)
    File.write!(Path.join(outside, "target"), "x")
    File.ln_s!(outside, Path.join(root, "dirlink"))
    File.ln_s!(Path.join(outside, "target"), Path.join(root, "filelink"))
    allow([root])

    assert {:error, :path_outside_allowed_roots} = resolve(Path.join(root, "filelink"))
    assert {:error, :path_outside_allowed_roots} = resolve(Path.join(root, "dirlink/target"))
    assert {:error, :path_outside_allowed_roots} = resolve(Path.join(root, "dirlink/new.json"))
  end

  @tag :tmp_dir
  test "a parent-directory segment in a missing tail is refused", %{tmp_dir: dir} do
    root = Path.join(dir, "state")
    File.mkdir_p!(root)
    allow([root])

    assert {:error, :path_outside_allowed_roots} =
             resolve(Path.join(root, "missing/../../escaped.json"))
  end

  @tag :tmp_dir
  test "a current-directory segment in a missing tail is refused", %{tmp_dir: dir} do
    root = Path.join(dir, "state")
    File.mkdir_p!(root)
    allow([root])

    assert {:error, :path_outside_allowed_roots} = resolve(Path.join(root, "missing/./a.json"))
  end

  @tag :tmp_dir
  test "a label match alone is not permission to write", %{tmp_dir: dir} do
    Application.put_env(:lease_plane, :file_write_allowed_roots, [])
    path = Path.join(dir, "a.json")

    assert {:ok, bound} =
             FileWriteExecutor.bound_target_surface(%{"path" => path}, [%{surface: surface(path)}])

    assert {:error, :path_outside_allowed_roots} = FileWriteExecutor.check_allowed_surface(bound)

    assert {:error, :path_outside_allowed_roots} =
             FileWriteExecutor.check_allowed_surface("repo://x")
  end

  test "an ignored root is named in a warning" do
    log =
      ExUnit.CaptureLog.capture_log(fn ->
        assert FileWriteExecutor.parse_roots("relative/dir:/") == []
      end)

    assert log =~ "relative/dir"
    assert log =~ "UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS"
  end

  @tag :tmp_dir
  test "the dry-run reports the refusal instead of a would-write", %{tmp_dir: dir} do
    Application.put_env(:lease_plane, :file_write_allowed_roots, [])
    path = Path.join(dir, "a.json")

    assert {:rejected, :path_outside_allowed_roots} =
             FileWriteExecutor.apply_effect(
               "00000000-0000-0000-0000-000000000000",
               %{"path" => path, "content" => "x"},
               [%{surface: surface(path)}]
             )

    refute File.exists?(path)
  end

  @tag :tmp_dir
  test "parse_roots drops a root that keeps a dot segment in a missing tail", %{tmp_dir: dir} do
    log =
      ExUnit.CaptureLog.capture_log(fn ->
        assert FileWriteExecutor.parse_roots("#{dir}/missing/..") == []
        assert FileWriteExecutor.parse_roots("#{dir}/missing/./data") == []
      end)

    assert log =~ "ignoring root"
  end

  @tag :tmp_dir
  test "parse_roots drops relative, root and empty entries", %{tmp_dir: dir} do
    assert FileWriteExecutor.parse_roots(nil) == []
    assert FileWriteExecutor.parse_roots("") == []
    assert FileWriteExecutor.parse_roots("/") == []
    assert FileWriteExecutor.parse_roots("relative/dir:./x") == []

    "file://" <> canonical = surface(dir)
    assert FileWriteExecutor.parse_roots("#{dir}/: #{dir} :relative") == [canonical]
  end

  test "a malformed configured value allows nothing" do
    Application.put_env(:lease_plane, :file_write_allowed_roots, "/tmp")
    assert {:error, :path_outside_allowed_roots} = resolve("/tmp/a.json")
  end
end
