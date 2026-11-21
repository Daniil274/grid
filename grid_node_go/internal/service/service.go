// Package service registers a paired node so it starts with the device: a
// systemd user unit on Linux, a Task Scheduler task and a Run entry on
// Windows, a launchd agent on macOS.
package service

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"

	"gridnode/internal/android"
)

// Options describe the node a service starts.
type Options struct {
	Executable string
	Server     string
	Workdir    string
	StateDir   string
	Driver     string
	Headless   bool
	Name       string
	Kind       string
}

// Arguments are the flags the service runs the node with.
func (o Options) Arguments() []string {
	arguments := []string{"--server", o.Server}
	if o.Workdir != "" {
		arguments = append(arguments, "--workdir", o.Workdir)
	}
	if o.StateDir != "" {
		arguments = append(arguments, "--state-dir", o.StateDir)
	}
	if o.Driver != "" {
		arguments = append(arguments, "--driver", o.Driver)
	}
	if o.Headless {
		arguments = append(arguments, "--headless")
	}
	if o.Name != "" {
		arguments = append(arguments, "--name", o.Name)
	}
	if o.Kind != "" {
		arguments = append(arguments, "--kind", o.Kind)
	}
	return arguments
}

// DefaultName is the name used when the options do not carry one.
const DefaultName = "grid-node"

// DisplayName is the node name, falling back to DefaultName.
func (o Options) DisplayName() string {
	if strings.TrimSpace(o.Name) == "" {
		return DefaultName
	}
	return o.Name
}

// Command is the executable and arguments, joined for a service file.
func (o Options) Command() string {
	parts := []string{quote(o.Executable)}
	for _, argument := range o.Arguments() {
		parts = append(parts, quote(argument))
	}
	return strings.Join(parts, " ")
}

func quote(value string) string {
	if value == "" {
		return `""`
	}
	if strings.ContainsAny(value, " \t\"'") {
		return `"` + strings.ReplaceAll(value, `"`, `\"`) + `"`
	}
	return value
}

// UnitPath is where the Linux systemd user unit lives.
func UnitPath() (string, error) {
	config, err := os.UserConfigDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(config, "systemd", "user", "grid-node.service"), nil
}

// RenderUnit is the systemd user unit for options.
func RenderUnit(o Options) string {
	return renderUnit(o, "default.target")
}

// RenderSystemUnit is the same service as a system unit, for a machine where
// no systemd user manager answers: a root shell over SSH, a headless box, a
// container. The system manager needs no session, so it starts the node at
// boot without anyone logging in.
func RenderSystemUnit(o Options) string {
	return renderUnit(o, "multi-user.target")
}

func renderUnit(o Options, wantedBy string) string {
	workdir := o.Workdir
	if workdir == "" {
		workdir = "."
	}
	return fmt.Sprintf(`[Unit]
Description=Grid node (%s)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=%s
WorkingDirectory=%s
Restart=always
RestartSec=5
Environment=HOME=%s

[Install]
WantedBy=%s
`, o.DisplayName(), o.Command(), workdir, homeDir(), wantedBy)
}

func homeDir() string {
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return home
}

// Install registers the service and starts it.
func Install(o Options) (string, error) {
	if err := prepareWorkdir(&o); err != nil {
		return "", err
	}
	if o.Executable == "" {
		executable := android.Self()
		if executable == "" {
			return "", fmt.Errorf("cannot find this binary")
		}
		o.Executable = executable
	}
	if o.Server == "" {
		return "", fmt.Errorf("a server url is required to install a node service")
	}
	switch runtime.GOOS {
	case "windows":
		return installWindows(o)
	case "darwin":
		return installLaunchd(o)
	case "android":
		// Android has neither systemd, launchd nor Task Scheduler to register in.
		return startOnAndroid(o), nil
	default:
		return installSystemd(o)
	}
}

// prepareWorkdir resolves the working folder to an absolute path and creates
// it. systemd chdirs into WorkingDirectory before it starts the binary, so a
// unit naming a folder that does not exist dies at once with status 200/CHDIR
// and restarts forever; a relative path would resolve against the user
// manager's own directory rather than the one the installer meant. An install
// that pairs a fresh machine would otherwise leave a service that never runs.
func prepareWorkdir(o *Options) error {
	if o.Workdir == "" {
		return nil
	}
	workdir, err := filepath.Abs(o.Workdir)
	if err != nil {
		return fmt.Errorf("cannot resolve the workspace %s: %w", o.Workdir, err)
	}
	if err := os.MkdirAll(workdir, 0o755); err != nil {
		return fmt.Errorf("cannot create the workspace %s: %w", workdir, err)
	}
	o.Workdir = workdir
	return nil
}

// startOnAndroid tells how to run the node where no service manager exists.
// Android kills a background process when the terminal leaves the screen unless
// the wake lock is held, so that is part of the answer.
func startOnAndroid(o Options) string {
	return "Android has no service manager, so nothing was registered; start the node with:\n" +
		"  " + o.Command() + " &\n" +
		"and keep it alive with: termux-wake-lock"
}

// systemUnitPath is where a system-wide unit lives. A variable, so a packager
// or a test can point it elsewhere.
var systemUnitPath = "/etc/systemd/system/grid-node.service"

// systemdRoute is where the unit can be registered: with the user's manager,
// with the system manager, or nowhere yet.
type systemdRoute int

const (
	// routeUserUnit: a user manager answers, so the unit belongs to the user.
	routeUserUnit systemdRoute = iota
	// routeSystemUnit: no user manager answers but this process runs as root,
	// so the system manager takes the unit and needs no session for it.
	routeSystemUnit
	// routeLater: neither can be reached now, so the unit is written and the
	// message says how to enable it once one can.
	routeLater
)

// chooseSystemdRoute picks where to register the unit. A root shell has no
// systemd user manager: neither XDG_RUNTIME_DIR nor DBUS_SESSION_BUS_ADDRESS
// is set and no user@0 service runs, so `systemctl --user` answers "Failed to
// connect to user scope bus via local transport" and the unit, though written,
// never starts. Root can always talk to the system manager, which needs no
// session at all, so that is where the unit goes in that case.
func chooseSystemdRoute(euid int, userManager, systemctl bool) systemdRoute {
	switch {
	case systemctl && userManager:
		return routeUserUnit
	case systemctl && euid == 0:
		return routeSystemUnit
	default:
		return routeLater
	}
}

func installSystemd(o Options) (string, error) {
	systemctl, _ := exec.LookPath("systemctl")
	reachable, env := userBus()
	switch chooseSystemdRoute(os.Geteuid(), reachable, systemctl != "") {
	case routeSystemUnit:
		return installSystemUnit(o, systemctl)
	case routeUserUnit:
		return installUserUnit(o, systemctl, env)
	default:
		return installUnitForLater(o, systemctl)
	}
}

// userBus reports whether a systemd user manager answers, and the environment
// that reaches it: the caller's own, or the one a root shell lacks.
func userBus() (bool, []string) {
	if dir := os.Getenv("XDG_RUNTIME_DIR"); dir != "" && hasBusSocket(dir) {
		return true, nil
	}
	dir := filepath.Join("/run/user", strconv.Itoa(os.Getuid()))
	if hasBusSocket(dir) {
		return true, []string{
			"XDG_RUNTIME_DIR=" + dir,
			"DBUS_SESSION_BUS_ADDRESS=unix:path=" + filepath.Join(dir, "bus"),
		}
	}
	return false, nil
}

func hasBusSocket(dir string) bool {
	info, err := os.Stat(filepath.Join(dir, "bus"))
	return err == nil && info.Mode()&os.ModeSocket != 0
}

// installUserUnit registers the unit with the user's manager, which is the
// ordinary case: an install started from the user's own session.
func installUserUnit(o Options, systemctl string, env []string) (string, error) {
	path, err := UnitPath()
	if err != nil {
		return "", err
	}
	if err := writeUnit(path, RenderUnit(o)); err != nil {
		return "", err
	}
	message := "wrote " + path
	_ = runEnv(env, systemctl, "--user", "daemon-reload")
	if err := runEnv(env, systemctl, "--user", "enable", "--now", "grid-node.service"); err != nil {
		message += fmt.Sprintf("; enabling it failed (%s) - start it with: systemctl --user enable --now grid-node.service", exitStatus(err))
	} else if err := runQuietEnv(env, systemctl, "--user", "is-active", "--quiet", "grid-node.service"); err != nil {
		// enable --now reports success even when the unit dies right away,
		// so a crashing service looked like a started one.
		message += "; enabled, but the service is not running now - see:" +
			" journalctl --user -u grid-node -n 50 --no-pager"
	} else {
		message += "; enabled and started with systemd --user"
	}
	message += enableLinger()
	return message, nil
}

// installSystemUnit registers the unit with the system manager: no session and
// no lingering are needed, so it also starts at boot on a headless machine.
func installSystemUnit(o Options, systemctl string) (string, error) {
	path := systemUnitPath
	if err := writeUnit(path, RenderSystemUnit(o)); err != nil {
		return "", err
	}
	message := "wrote " + path + " (a system service: no systemd user manager answers here)"
	if err := run(systemctl, "daemon-reload"); err != nil {
		return message + fmt.Sprintf("; systemd did not reload (%s) - run: systemctl daemon-reload", exitStatus(err)), nil
	}
	if err := run(systemctl, "enable", "--now", "grid-node.service"); err != nil {
		message += fmt.Sprintf("; enabling it failed (%s) - start it with: systemctl enable --now grid-node.service", exitStatus(err))
	} else if err := runQuiet(systemctl, "is-active", "--quiet", "grid-node.service"); err != nil {
		message += "; enabled, but the service is not running now - see:" +
			" journalctl -u grid-node -n 50 --no-pager"
	} else {
		message += "; enabled and started with systemd"
	}
	if earlier, err := UnitPath(); err == nil && earlier != path {
		if _, err := os.Stat(earlier); err == nil {
			// An install that could not start its user unit left one here; it
			// is idle now, and saying so stops it from looking like the real one.
			message += "; the earlier user unit at " + earlier + " stays idle - remove it"
		}
	}
	if user := os.Getenv("SUDO_USER"); user != "" && user != "root" {
		message += "; it runs as root because the installer ran under sudo" +
			" - to run it as " + user + ", pair the device again without sudo"
	}
	return message, nil
}

// installUnitForLater writes the user unit where its manager will read it on
// the next login. Nothing is started: a service must not be reported as
// started when no manager took it.
func installUnitForLater(o Options, systemctl string) (string, error) {
	path, err := UnitPath()
	if err != nil {
		return "", err
	}
	if err := writeUnit(path, RenderUnit(o)); err != nil {
		return "", err
	}
	message := "wrote " + path
	if systemctl == "" {
		return message + "; systemctl not found - start it with: systemctl --user enable --now grid-node.service", nil
	}
	message += "; no systemd user manager answers here, so it is not started yet" +
		" - it starts at your next login, or enable it now with:" +
		" systemctl --user enable --now grid-node.service"
	return message, nil
}

// writeUnit makes the folder of the unit and writes it.
func writeUnit(path, unit string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	return os.WriteFile(path, []byte(unit), 0o644)
}

// enableLinger makes a user service start at boot. Without lingering, a
// systemd user manager runs only while that user has a session, so the unit is
// "enabled" yet nothing starts until someone logs in - the usual surprise on a
// server reached over SSH. Enabling it needs the rights to do so; when that
// fails the message names the command instead of claiming success.
func enableLinger() string {
	loginctl, err := exec.LookPath("loginctl")
	if err != nil {
		return ""
	}
	// loginctl takes a user name or a numeric id; the id always exists, where
	// USER may be unset in the environment an installer is started from.
	account := strconv.Itoa(os.Getuid())
	output, err := exec.Command(loginctl, "show-user", account, "-p", "Linger").Output()
	if err != nil {
		return ""
	}
	if strings.TrimSpace(string(output)) == "Linger=yes" {
		return ""
	}
	if err := runQuiet(loginctl, "enable-linger", account); err != nil {
		return "; without a login session it starts only at sign-in - run: loginctl enable-linger " + account
	}
	return "; enabled lingering, so it also starts at boot without a login"
}

func installLaunchd(o Options) (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	path := filepath.Join(home, "Library", "LaunchAgents", "chat.grid.node.plist")
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return "", err
	}
	arguments := []string{o.Executable}
	arguments = append(arguments, o.Arguments()...)
	var items strings.Builder
	for _, argument := range arguments {
		items.WriteString("    <string>" + escapeXML(argument) + "</string>\n")
	}
	plist := fmt.Sprintf(`<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>chat.grid.node</string>
  <key>ProgramArguments</key>
  <array>
%s  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
`, items.String())
	if err := os.WriteFile(path, []byte(plist), 0o644); err != nil {
		return "", err
	}
	message := "wrote " + path
	if launchctl, err := exec.LookPath("launchctl"); err == nil {
		_ = run(launchctl, "unload", path)
		if err := run(launchctl, "load", "-w", path); err != nil {
			message += fmt.Sprintf("; loading it failed (%v)", err)
		} else {
			message += "; loaded with launchd"
		}
	}
	return message, nil
}

func installWindows(o Options) (string, error) {
	config, err := os.UserConfigDir()
	if err != nil {
		return "", err
	}
	dir := filepath.Join(config, "grid-node")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", err
	}
	command := o.Command()
	batch := filepath.Join(dir, "grid-node.cmd")
	if err := os.WriteFile(batch, []byte("@echo off\r\n"+command+"\r\n"), 0o644); err != nil {
		return "", err
	}
	// The .cmd starts the node in a visible console; the .vbs below starts the
	// same .cmd with the window hidden, so the Run entry and the immediate
	// start below are silent - no console flashes at sign-in.
	silent := filepath.Join(dir, "grid-node-silent.vbs")
	if err := os.WriteFile(silent, []byte(silentLauncher(batch)), 0o644); err != nil {
		return "", err
	}
	windows := `wscript.exe "` + silent + `"`
	message := "wrote " + batch + " (run it to see the node's console)" +
		"; " + silent + " starts it with no window"
	if schtasks, err := exec.LookPath("schtasks"); err == nil {
		// The task starts the silent launcher too: a console-less sign-in.
		if err := runQuiet(schtasks, "/Create", "/SC", "ONLOGON", "/TN", "GridNode", "/TR", windows, "/F"); err != nil {
			message += fmt.Sprintf("; could not register the logon task (%s)"+
				" - creating an at-sign-in task needs administrator rights once, so"+
				" it was skipped; the Run entry starts the node at sign-in anyway", exitStatus(err))
		} else {
			message += "; scheduled task GridNode starts the node at sign-in"
		}
	}
	if reg, err := exec.LookPath("reg"); err == nil {
		if err := runQuiet(reg, "add", `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, "/v", "GridNode", "/t", "REG_SZ", "/d", windows, "/f"); err != nil {
			message += fmt.Sprintf("; adding the Run entry failed (%s)"+
				" - it holds the autostart, so retry once from an administrator shell", exitStatus(err))
		} else {
			message += "; Run entry GridNode starts the node at sign-in"
		}
	}
	// An install ends with a working node, not only with a registry: start it
	// now, detached and hidden, so the device is online the moment this ends.
	if wscript, err := exec.LookPath("wscript.exe"); err == nil {
		if err := exec.Command(wscript, silent).Start(); err != nil {
			message += fmt.Sprintf("; starting it now failed (%v) - start it with: %s", err, windows)
		} else {
			message += "; started in the background, with no window - give it a few seconds to connect"
		}
	} else {
		message += "; wscript.exe not found, so start it with: " + windows
	}
	return message, nil
}

// silentLauncher is the .vbs that starts the batch with no console window:
// WshShell.Run's window style 0 hides it, and False means it need not wait.
func silentLauncher(batch string) string {
	return "' Grid node launcher: starts grid-node.cmd with no console window.\r\n" +
		"CreateObject(\"WScript.Shell\").Run " + vbsQuote(batch) + ", 0, False\r\n"
}

// vbsQuote wraps a path in the quotes a Run command line wants.
func vbsQuote(value string) string {
	return `"` + strings.ReplaceAll(value, `"`, `""`) + `"`
}

// runQuiet reports only whether the command worked, not its output: a tool
// that failed in another code page would only add mojibake to the message.
func runQuiet(name string, args ...string) error {
	return runQuietEnv(nil, name, args...)
}

// runEnv is run with extra environment: the user bus a root shell lacks.
func runEnv(env []string, name string, args ...string) error {
	command := exec.Command(name, args...)
	if env != nil {
		command.Env = append(os.Environ(), env...)
	}
	output, err := command.CombinedOutput()
	if err != nil {
		return fmt.Errorf("%s: %w: %s", strings.Join(append([]string{name}, args...), " "), err, strings.TrimSpace(string(output)))
	}
	return nil
}

// runQuietEnv is runQuiet with extra environment.
func runQuietEnv(env []string, name string, args ...string) error {
	command := exec.Command(name, args...)
	if env != nil {
		command.Env = append(os.Environ(), env...)
	}
	return command.Run()
}

// exitStatus spells an exit error out, without the output it carried.
func exitStatus(err error) string {
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		return fmt.Sprintf("exit status %d", exit.ExitCode())
	}
	return err.Error()
}

func run(name string, args ...string) error {
	return runEnv(nil, name, args...)
}

func escapeXML(value string) string {
	replacer := strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;", `"`, "&quot;")
	return replacer.Replace(value)
}
