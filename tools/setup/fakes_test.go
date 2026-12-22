package main

import (
	"errors"
	"io"
	"io/fs"
	"path/filepath"
	"strings"
	"time"
)

// recordedRun is one System.Run call captured by fakeSystem.
type recordedRun struct {
	dir   string
	argv  []string
	stdin string
}

// fakeSystem implements System for tests: canned PATH/filesystem state and
// recorded commands. No real processes, no real installs, no network.
type fakeSystem struct {
	onPath   map[string]bool
	dirs     map[string]bool
	files    map[string][]byte
	envVars  map[string]string
	hostname string

	// runErr fails every Run when non-nil. onRun mutates the fake mid-run
	// (e.g. a winget install putting the tool on PATH).
	runErr error
	onRun  func(f *fakeSystem, argv []string)

	runs   []recordedRun
	mkdirs []string
	writes map[string][]byte
}

func newFake() *fakeSystem {
	return &fakeSystem{
		onPath:   map[string]bool{},
		dirs:     map[string]bool{},
		files:    map[string][]byte{},
		envVars:  map[string]string{},
		hostname: "testhost",
		writes:   map[string][]byte{},
	}
}

func (f *fakeSystem) LookPath(name string) (string, error) {
	if f.onPath[name] {
		return name, nil
	}
	return "", errors.New("fake: not on PATH: " + name)
}

func (f *fakeSystem) Stat(path string) (fs.FileInfo, error) {
	if f.dirs[path] {
		return fakeFI{name: filepath.Base(path), dir: true}, nil
	}
	if data, ok := f.files[path]; ok {
		return fakeFI{name: filepath.Base(path), size: int64(len(data))}, nil
	}
	return nil, fs.ErrNotExist
}

func (f *fakeSystem) ReadFile(path string) ([]byte, error) {
	if data, ok := f.files[path]; ok {
		return data, nil
	}
	return nil, fs.ErrNotExist
}

func (f *fakeSystem) WriteFile(path string, data []byte, perm fs.FileMode) error {
	f.writes[path] = append([]byte(nil), data...)
	f.files[path] = data
	return nil
}

func (f *fakeSystem) MkdirAll(path string, perm fs.FileMode) error {
	f.mkdirs = append(f.mkdirs, path)
	f.dirs[path] = true
	return nil
}

func (f *fakeSystem) Getenv(key string) string { return f.envVars[key] }

func (f *fakeSystem) Hostname() (string, error) {
	if f.hostname == "" {
		return "", errors.New("fake: no hostname")
	}
	return f.hostname, nil
}

func (f *fakeSystem) Run(dir string, stdin io.Reader, stdout, stderr io.Writer, argv ...string) error {
	var in string
	if stdin != nil {
		b, err := io.ReadAll(stdin)
		if err != nil {
			return err
		}
		in = string(b)
	}
	f.runs = append(f.runs, recordedRun{dir: dir, argv: append([]string(nil), argv...), stdin: in})
	if f.onRun != nil {
		f.onRun(f, argv)
	}
	return f.runErr
}

// runLines renders each recorded invocation as one "a b c" string for
// order/content assertions.
func runLines(f *fakeSystem) []string {
	var out []string
	for _, r := range f.runs {
		out = append(out, strings.Join(r.argv, " "))
	}
	return out
}

type fakeFI struct {
	name string
	size int64
	dir  bool
}

func (fi fakeFI) Name() string       { return fi.name }
func (fi fakeFI) Size() int64        { return fi.size }
func (fi fakeFI) IsDir() bool        { return fi.dir }
func (fi fakeFI) ModTime() time.Time { return time.Time{} }
func (fi fakeFI) Sys() any           { return nil }
func (fi fakeFI) Mode() fs.FileMode {
	if fi.dir {
		return fs.ModeDir | 0o755
	}
	return 0o644
}
