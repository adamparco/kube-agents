# Repository Capability Packs

Place custom or extended `kube-agents.capability/v1` packs here as:

```text
.kube-agents/capabilities/<pack-name>/capability.yaml
```

Keep this directory behind CODEOWNERS review alongside the rest of `.kube-agents/`.

## Rules

- A new `<pack-name>` adds a repository-scoped capability pack.
- A `<pack-name>` matching a built-in pack may add non-red-line metadata, bounded `criteria`, or new files under `references/`.
- Repository packs cannot strip, empty, or alter any built-in pack's `red_lines`, disable `strict` mode, widen `criteria_bounds`, or shadow a built-in reference file.
- Keep all `references[]` relative to the pack directory with no `..` segments or symbolic links.
