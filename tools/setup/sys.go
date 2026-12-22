package main

import (
	"io"
	"io/fs"
	"os"
	"os/exec"
)

// System is the seam every step talks to instead of touching the OS
// directly. The real implementation is realSystem; tests substitute a fake,
// mirroring setup.py's injectable ask/which/run_cmd seams.
type System interface {
	// LookPath resolves an executable name on PATH.
	LookPath(name string) (string, error)
	Stat(path string) (fs.FileInfo, error)
	ReadFile(path string) ([]byte, error)
	WriteFile(path string, data []byte, perm fs.FileMode) error
	MkdirAll(path string, perm fs.FileMode) error
	Getenv(key string) string
	Hostname() (string, error)
	// Run executes argv in dir, wiring stdin/stdout/stderr through.
	Run(dir string, stdin io.Reader, stdout, stderr io.Writer, argv ...string) error
}

type realSystem struct{}

func (realSystem) LookPath(name string) (string, error) { return exec.LookPath(name) }
func (realSystem) Stat(path string) (fs.FileInfo, error) {
	return os.Stat(path)
}
func (realSystem) ReadFile(path string) ([]byte, error) { return os.ReadFile(path) }
func (realSystem) WriteFile(path string, data []byte, perm fs.FileMode) error {
	return os.WriteFile(path, data, perm)
}
func (realSystem) MkdirAll(path string, perm fs.FileMode) error {
	return os.MkdirAll(path, perm)
}
func (realSystem) Getenv(key string) string         { return os.Getenv(key) }
func (realSystem) Hostname() (string, error)        { return os.Hostname() }
func (realSystem) Run(dir string, stdin io.Reader, stdout, stderr io.Writer, argv ...string) error {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Dir = dir
	cmd.Stdin = stdin
	cmd.Stdout = stdout
	cmd.Stderr = stderr
	return cmd.Run()
}
