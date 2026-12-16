//go:build unix

package main

import "syscall"

func protectNewFiles() { syscall.Umask(0077) }
