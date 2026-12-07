# Ergon Usage add-on releases

When a change affects the installed Home Assistant add-on, bump `version` in
`ergon_usage/config.yaml` in the same change. Use a patch bump for a bug fix
unless the user specifies another version. Verify the version bump before
committing or pushing so Home Assistant can offer the update.
