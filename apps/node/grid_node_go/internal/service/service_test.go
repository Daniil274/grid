package service

import (
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRenderUnitNamesTheBinaryAndServer(t *testing.T) {
	unit := RenderUnit(Options{
		Executable: "/opt/grid node/grid-node",
		Server:     "https://grid.example",
		Workdir:    "/home/user/GridWorkspace",
		StateDir:   "/home/user/.grid-node",
		Driver:     "all",
		Name:       "Laptop",
		Kind:       "desktop",
	})
	for _, expected := range []string{
		"ExecStart=\"/opt/grid node/grid-node\" --server https://grid.example",
		"--workdir /home/user/GridWorkspace",
		"--state-dir /home/user/.grid-node",
		"--driver all",
		"WorkingDirectory=/home/user/GridWorkspace",
		"Restart=always",
		"WantedBy=default.target",
	} {
		if !strings.Contains(unit, expected) {
			t.Fatalf("unit lacks %q:\n%s", expected, unit)
		}
	}
}

func TestArgumentsAndQuoting(t *testing.T) {
	options := Options{Executable: "grid-node", Server: "https://grid.example", Headless: true, Name: "My PC"}
	arguments := options.Arguments()
	joined := strings.Join(arguments, " ")
	if !strings.Contains(joined, "--server https://grid.example") {
		t.Fatalf("arguments are %v", arguments)
	}
	if !strings.Contains(joined, "--headless") {
		t.Fatalf("headless is missing: %v", arguments)
	}
	if !strings.Contains(options.Command(), `"My PC"`) {
		t.Fatalf("a name with a space was not quoted: %s", options.Command())
	}
}

func TestSilentLauncherQuotesTheBatch(t *testing.T) {
	launcher := silentLauncher(`C:\Users\dan ii\grid-node\grid-node.cmd`)
	for _, expected := range []string{
		`CreateObject("WScript.Shell").Run`,
		`"C:\Users\dan ii\grid-node\grid-node.cmd"`,
		`, 0, False`,
	} {
		if !strings.Contains(launcher, expected) {
			t.Fatalf("the launcher lacks %q:\n%s", expected, launcher)
		}
	}
}

func TestVbsQuoteDoublesInnerQuotes(t *testing.T) {
	if got := vbsQuote(`C:\a "b"`); got != `"C:\a ""b"""` {
		t.Fatalf("vbsQuote gave %q", got)
	}
}

func TestInstallNeedsAServer(t *testing.T) {
	if _, err := Install(Options{Executable: "grid-node"}); err == nil {
		t.Fatal("install without a server succeeded")
	}
}

func TestInstallCreatesTheWorkingFolderTheUnitNames(t *testing.T) {
	workdir := filepath.Join(t.TempDir(), "GridWorkspace")
	options := Options{Workdir: workdir}
	if err := prepareWorkdir(&options); err != nil {
		t.Fatalf("prepareWorkdir: %v", err)
	}
	info, err := os.Stat(workdir)
	if err != nil || !info.IsDir() {
		t.Fatalf("the working folder was not created: %v", err)
	}
	if !filepath.IsAbs(options.Workdir) {
		t.Fatalf("the working folder stayed relative: %s", options.Workdir)
	}
	unit := RenderUnit(options)
	if !strings.Contains(unit, "WorkingDirectory="+workdir) {
		t.Fatalf("the unit does not name the created folder:\n%s", unit)
	}
}

func TestPrepareWorkdirAcceptsAnEmptyFolder(t *testing.T) {
	options := Options{}
	if err := prepareWorkdir(&options); err != nil {
		t.Fatalf("an empty working folder failed: %v", err)
	}
	if options.Workdir != "" {
		t.Fatalf("an empty working folder became %q", options.Workdir)
	}
}

func TestAndroidRegistersNothingAndSaysHowToStart(t *testing.T) {
	message := startOnAndroid(Options{Executable: "/data/data/com.termux/files/home/grid-node",
		Server: "https://grid.example", Kind: "desktop"})
	for _, expected := range []string{
		"no service manager",
		"--server https://grid.example",
		"termux-wake-lock",
	} {
		if !strings.Contains(message, expected) {
			t.Fatalf("the Android answer lacks %q:\n%s", expected, message)
		}
	}
}

func TestSystemdRouteChoosesWhereTheUnitGoes(t *testing.T) {
	for _, test := range []struct {
		name      string
		euid      int
		userBus   bool
		systemctl bool
		want      systemdRoute
	}{
		// An ordinary install from the user's own session.
		{"user session", 1000, true, true, routeUserUnit},
		// A root shell over SSH: no user manager answers, but root can always
		// talk to the system manager, which needs no session.
		{"root shell", 0, false, true, routeSystemUnit},
		// Root with a user manager of its own (lingering) keeps the user unit.
		{"root with a user manager", 0, true, true, routeUserUnit},
		// A user without a manager cannot use the system one either: the unit
		// waits for the next login instead of pretending to run.
		{"user without a manager", 1000, false, true, routeLater},
		{"no systemctl", 1000, false, false, routeLater},
	} {
		if got := chooseSystemdRoute(test.euid, test.userBus, test.systemctl); got != test.want {
			t.Fatalf("%s: route is %v, want %v", test.name, got, test.want)
		}
	}
}

func TestSystemUnitStartsAtBootWithoutASession(t *testing.T) {
	unit := RenderSystemUnit(Options{Executable: "/opt/grid-node/grid-node", Server: "https://grid.example"})
	if !strings.Contains(unit, "WantedBy=multi-user.target") {
		t.Fatalf("the system unit is not pulled in at boot:\n%s", unit)
	}
	if strings.Contains(unit, "WantedBy=default.target") {
		t.Fatalf("the system unit wants a graphical login:\n%s", unit)
	}
	if !strings.Contains(unit, "ExecStart=/opt/grid-node/grid-node --server https://grid.example") {
		t.Fatalf("the system unit does not start the node:\n%s", unit)
	}
}

func TestUserUnitStillWaitsForTheLogin(t *testing.T) {
	unit := RenderUnit(Options{Executable: "grid-node", Server: "https://grid.example"})
	if !strings.Contains(unit, "WantedBy=default.target") {
		t.Fatalf("the user unit lost its target:\n%s", unit)
	}
}

func TestUserBusIsFoundThroughItsSocket(t *testing.T) {
	dir := t.TempDir()
	listener, err := net.Listen("unix", filepath.Join(dir, "bus"))
	if err != nil {
		t.Skipf("no unix sockets here: %v", err)
	}
	defer listener.Close()
	t.Setenv("XDG_RUNTIME_DIR", dir)
	if reachable, env := userBus(); !reachable || env != nil {
		t.Fatalf("a user manager with a bus was not found: reachable=%v env=%v", reachable, env)
	}
}

func TestUserBusIsMissingWithoutASocket(t *testing.T) {
	t.Setenv("XDG_RUNTIME_DIR", t.TempDir())
	if reachable, _ := userBus(); reachable {
		t.Skip("this machine has a user manager for every user id; nothing to check")
	}
}

// fakeSystemctl writes a systemctl that records its arguments and answers as
// asked, so a registration can be checked without systemd.
func fakeSystemctl(t *testing.T, active bool) (path, log string) {
	t.Helper()
	dir := t.TempDir()
	log = filepath.Join(dir, "calls")
	path = filepath.Join(dir, "systemctl")
	status := "0"
	if !active {
		status = "1"
	}
	script := "#!/bin/sh\n" +
		"echo \"$@\" >> " + log + "\n" +
		"case \"$1\" in is-active) exit " + status + " ;; esac\n" +
		"exit 0\n"
	if err := os.WriteFile(path, []byte(script), 0o755); err != nil {
		t.Fatalf("writing the fake systemctl: %v", err)
	}
	return path, log
}

func TestSystemUnitIsEnabledWithTheSystemManager(t *testing.T) {
	systemctl, calls := fakeSystemctl(t, true)
	old := systemUnitPath
	systemUnitPath = filepath.Join(t.TempDir(), "etc", "systemd", "system", "grid-node.service")
	defer func() { systemUnitPath = old }()

	message, err := installSystemUnit(Options{Executable: "/opt/grid-node/grid-node",
		Server: "https://grid.example", Workdir: "/root/GridWorkspace"}, systemctl)
	if err != nil {
		t.Fatalf("installSystemUnit: %v", err)
	}
	unit, err := os.ReadFile(systemUnitPath)
	if err != nil {
		t.Fatalf("the system unit was not written: %v", err)
	}
	for _, expected := range []string{"WantedBy=multi-user.target", "WorkingDirectory=/root/GridWorkspace"} {
		if !strings.Contains(string(unit), expected) {
			t.Fatalf("the unit lacks %q:\n%s", expected, unit)
		}
	}
	recorded, err := os.ReadFile(calls)
	if err != nil {
		t.Fatalf("the system manager was never asked: %v", err)
	}
	for _, expected := range []string{"daemon-reload", "enable --now grid-node.service", "is-active --quiet grid-node.service"} {
		if !strings.Contains(string(recorded), expected) {
			t.Fatalf("systemctl was not called with %q:\n%s", expected, recorded)
		}
	}
	if strings.Contains(string(recorded), "--user") {
		t.Fatalf("a system unit was registered with the user manager:\n%s", recorded)
	}
	if !strings.Contains(message, "enabled and started with systemd") {
		t.Fatalf("the answer does not name the system service: %s", message)
	}
	if !strings.Contains(message, "system service") {
		t.Fatalf("the answer does not say a system service was written: %s", message)
	}
}

func TestSystemUnitThatDiesIsNotCalledStarted(t *testing.T) {
	systemctl, _ := fakeSystemctl(t, false)
	old := systemUnitPath
	systemUnitPath = filepath.Join(t.TempDir(), "grid-node.service")
	defer func() { systemUnitPath = old }()

	message, err := installSystemUnit(Options{Executable: "grid-node", Server: "https://grid.example"}, systemctl)
	if err != nil {
		t.Fatalf("installSystemUnit: %v", err)
	}
	if !strings.Contains(message, "not running now") {
		t.Fatalf("a dead service was reported as started: %s", message)
	}
	if strings.Contains(message, "enabled and started") {
		t.Fatalf("a dead service was reported as started: %s", message)
	}
}
