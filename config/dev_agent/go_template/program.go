package main

import (
	"errors"
	"fmt"
	"io"
)

const usage = "usage: program [--help] [NAME]"

// run is the logic of the program. Keep it here, so that the tests can call it.
// It writes the text to print to out, and returns the error to show.
func run(args []string, out io.Writer) error {
	switch {
	case len(args) == 0:
		fmt.Fprintln(out, greeting("world"))
	case len(args) == 1 && (args[0] == "--help" || args[0] == "-h"):
		fmt.Fprintln(out, usage)
	case len(args) == 1:
		fmt.Fprintln(out, greeting(args[0]))
	default:
		return errors.New(usage)
	}
	return nil
}

func greeting(name string) string {
	return "hello, " + name
}
