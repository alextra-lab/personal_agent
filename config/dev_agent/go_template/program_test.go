package main

import (
	"bytes"
	"testing"
)

func TestANameIsGreeted(t *testing.T) {
	var out bytes.Buffer
	if err := run([]string{"Ada"}, &out); err != nil {
		t.Fatal(err)
	}
	if got := out.String(); got != "hello, Ada\n" {
		t.Fatalf("got %q", got)
	}
}

func TestHelpPrintsTheUsage(t *testing.T) {
	var out bytes.Buffer
	if err := run([]string{"--help"}, &out); err != nil {
		t.Fatal(err)
	}
	if got := out.String(); got != usage+"\n" {
		t.Fatalf("got %q", got)
	}
}

func TestTwoNamesAreRefused(t *testing.T) {
	var out bytes.Buffer
	err := run([]string{"a", "b"}, &out)
	if err == nil || err.Error() != usage {
		t.Fatalf("got %v", err)
	}
}
