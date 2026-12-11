// Package main builds OTM's Caddy binary with the upstream standard modules.
package main

import (
	_ "time/tzdata"

	caddycmd "github.com/caddyserver/caddy/v2/cmd"
	_ "github.com/caddyserver/caddy/v2/modules/standard"
)

// main uses the upstream CLI and keeps Caddy's module version in the binary's build information.
func main() {
	caddycmd.Main()
}
