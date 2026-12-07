// Command configcheck prints every reason interlock at INTERLOCK_REF would
// reject a rendered pipeline file as CONFIG_INVALID: it decodes the file as
// Terraform stores it, checks the PK against pipeline.id, then runs
// ValidatePipelineConfig and ExecutionFitErrors (make check-configs).
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"gopkg.in/yaml.v3"

	"github.com/dwsmith1983/interlock/pkg/types"
	"github.com/dwsmith1983/interlock/pkg/validation"
)

func main() {
	timeout := flag.Duration("sfn-timeout", 0, "the module's sfn_timeout_seconds as a duration")
	flag.Parse()
	if flag.NArg() == 0 || *timeout <= 0 {
		fmt.Fprintln(os.Stderr, "usage: configcheck -sfn-timeout <duration> <pipeline file>...")
		os.Exit(2)
	}
	failed := false
	for _, path := range flag.Args() {
		for _, msg := range check(path, *timeout) {
			fmt.Printf("%s: %s\n", path, msg)
			failed = true
		}
	}
	if failed {
		os.Exit(1)
	}
	fmt.Printf("%d pipeline files pass interlock's config validation\n", flag.NArg())
}

func check(path string, timeout time.Duration) []string {
	raw, err := os.ReadFile(path)
	if err != nil {
		return []string{err.Error()}
	}
	var doc any
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		return []string{"yaml: " + err.Error()}
	}
	data, err := json.Marshal(doc)
	if err != nil {
		return []string{"json: " + err.Error()}
	}
	var cfg types.PipelineConfig
	if err := json.Unmarshal(data, &cfg); err != nil {
		return []string{"unmarshal config: " + err.Error()}
	}
	if id := strings.TrimSuffix(filepath.Base(path), filepath.Ext(path)); cfg.Pipeline.ID != id {
		return []string{fmt.Sprintf("PK id %q does not match pipeline.id %q", id, cfg.Pipeline.ID)}
	}
	return append(validation.ValidatePipelineConfig(&cfg), validation.ExecutionFitErrors(&cfg, timeout)...)
}
