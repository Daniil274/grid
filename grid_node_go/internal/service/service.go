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
WantedBy=default.target
`, o.DisplayName(), o.Command(), workdir, homeDir())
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

func installSystemd(o Options) (string, error) {
	path, err := UnitPath()
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return "", err
	}
	if err := os.WriteFile(path, []byte(RenderUnit(o)), 0o644); err != nil {
		return "", err
	}
	message := "wrote " + path
	if systemctl, err := exec.LookPath("systemctl"); err == nil {
		_ = run(systemctl, "--user", "daemon-reload")
		if err := run(systemctl, "--user", "enable", "--now", "grid-node.service"); err != nil {
			message += fmt.Sprintf("; enabling it failed (%v) - start it with: systemctl --user enable --now grid-node.service", err)
		} else if err := runQuiet(systemctl, "--user", "is-active", "--quiet", "grid-node.service"); err != nil {
			// enable --now reports success even when the unit dies right away,
			// so a crashing service looked like a started one.
			message += "; enabled, but the service is not running now - see:" +
				" journalctl --user -u grid-node -n 50 --no-pager"
		} else {
			message += "; enabled and started with systemd --user"
		}
		message += enableLinger()
	} else {
		message += "; systemctl not found - start it with: systemctl --user enable --now grid-node.service"
	}
	return message, nil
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
	command := exec.Command(name, args...)
	if err := command.Run(); err != nil {
		return err
	}
	return nil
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
	command := exec.Command(name, args...)
	output, err := command.CombinedOutput()
	if err != nil {
		return fmt.Errorf("%s: %w: %s", strings.Join(append([]string{name}, args...), " "), err, strings.TrimSpace(string(output)))
	}
	return nil
}

func escapeXML(value string) string {
	replacer := strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;", `"`, "&quot;")
	return replacer.Replace(value)
}
