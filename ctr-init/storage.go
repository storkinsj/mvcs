// Volumes on an NFS server. The storage card is moved into a network namespace of its own before
// the mount. An NFS mount keeps using the namespace it was made in, so the files stay reachable
// while the card, its address and the server do not exist in the namespace the workload runs in.
package main

import (
	"encoding/binary"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

type storage struct {
	MAC     string `json:"mac"`     // of the card on the storage network
	Address string `json:"address"` // ours there, ADDR/BITS; there is no gateway
	Server  string `json:"server"`
	Export  string `json:"export"`
	Folder  string `json:"folder"`  // directory of the export that holds this container's volumes
	Subpath string `json:"subpath"` // where that directory really is in the export (a CephFS subvolume); Folder if empty
	Version string `json:"version"` // NFS version, default 4.1
}

const (
	sysSetns     = 308 // amd64
	iflaNetNsFd  = 28
	siocsifaddr  = 0x8916
	siocsifnetms = 0x891c
)

func findLink(mac string) (name string, index int, err error) {
	for i := 0; i < 100; i++ {
		ifs, err := net.Interfaces()
		if err != nil {
			return "", 0, err
		}
		for _, f := range ifs {
			if strings.EqualFold(f.HardwareAddr.String(), mac) {
				return f.Name, f.Index, nil
			}
		}
		time.Sleep(50 * time.Millisecond)
	}
	return "", 0, fmt.Errorf("no network card with address %s", mac)
}

func moveLink(index, nsfd int) error {
	msg := make([]byte, 40) // nlmsghdr, ifinfomsg, one u32 attribute
	le := binary.LittleEndian
	le.PutUint32(msg[0:], uint32(len(msg)))
	le.PutUint16(msg[4:], syscall.RTM_NEWLINK)
	le.PutUint16(msg[6:], syscall.NLM_F_REQUEST|syscall.NLM_F_ACK)
	le.PutUint32(msg[20:], uint32(index))
	le.PutUint16(msg[32:], 8)
	le.PutUint16(msg[34:], iflaNetNsFd)
	le.PutUint32(msg[36:], uint32(nsfd))
	fd, err := syscall.Socket(syscall.AF_NETLINK, syscall.SOCK_RAW, syscall.NETLINK_ROUTE)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	if err := syscall.Sendto(fd, msg, 0, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK}); err != nil {
		return err
	}
	reply := make([]byte, 4096)
	n, _, err := syscall.Recvfrom(fd, reply, 0)
	if err != nil {
		return err
	}
	if n < 20 || le.Uint16(reply[4:]) != syscall.NLMSG_ERROR {
		return fmt.Errorf("unexpected netlink reply")
	}
	if code := int32(le.Uint32(reply[16:])); code != 0 {
		return syscall.Errno(-code)
	}
	return nil
}

func setAddress(name string, ip net.IP, mask net.IPMask) error {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM, 0)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	for _, set := range []struct {
		request uintptr
		value   []byte
	}{{siocsifaddr, ip}, {siocsifnetms, mask}} {
		var req struct {
			name   [16]byte
			family uint16
			port   uint16
			addr   [4]byte
			_      [16]byte
		}
		copy(req.name[:], name)
		req.family = syscall.AF_INET
		copy(req.addr[:], set.value)
		if _, _, e := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), set.request, uintptr(unsafe.Pointer(&req))); e != 0 {
			return e
		}
	}
	return nil
}

// mountStorage puts this container's folder of the export on dir.
func mountStorage(s storage, dir string) error {
	if s.Folder == "" || s.Folder != filepath.Base(s.Folder) || strings.HasPrefix(s.Folder, ".") {
		return fmt.Errorf("bad storage folder %q", s.Folder)
	}
	const share = "/share"
	sub := ""
	if s.Subpath != "" {
		for _, part := range strings.Split(s.Subpath, "/") {
			if part == "" || part == "." || part == ".." {
				return fmt.Errorf("bad storage subpath %q", s.Subpath)
			}
		}
		sub = filepath.Clean(s.Subpath)
	}
	if err := mountExport(s, share); err != nil {
		return err
	}
	// only the folder stays mounted; the rest of the export leaves the tree again
	defer func() {
		if err := syscall.Unmount(share, syscall.MNT_DETACH); err != nil {
			logf("unmount export: %v", err)
		}
	}()
	folder := filepath.Join(share, s.Folder)
	if sub != "" {
		// the host made this directory and put a size limit on it; the guest must not make its own
		folder = filepath.Join(share, sub)
	} else if err := os.Mkdir(folder, 0o700); err != nil && !os.IsExist(err) {
		return err
	}
	if info, err := os.Lstat(folder); err != nil || !info.IsDir() {
		return fmt.Errorf("%s on the server is not a directory", s.Folder)
	}
	return mount(folder, dir, "", syscall.MS_BIND, "")
}

// mountExport mounts the export on dir from inside a private network namespace.
func mountExport(s storage, dir string) error {
	ip, subnet, err := net.ParseCIDR(s.Address)
	if err != nil || ip.To4() == nil {
		return fmt.Errorf("storage address %q is not IPv4 ADDR/BITS", s.Address)
	}
	server := net.ParseIP(s.Server)
	if server == nil || !subnet.Contains(server) {
		return fmt.Errorf("storage server %q is not on %s", s.Server, subnet)
	}
	name, index, err := findLink(s.MAC)
	if err != nil {
		return err
	}
	version := s.Version
	if version == "" {
		version = "4.1"
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}

	// namespaces belong to threads; if switching back fails the thread is never reused
	runtime.LockOSThread()
	const self = "/proc/thread-self/ns/net"
	home, err := os.Open(self)
	if err != nil {
		return err
	}
	defer home.Close()
	if err := syscall.Unshare(syscall.CLONE_NEWNET); err != nil {
		return fmt.Errorf("new network namespace: %w", err)
	}
	private, err := os.Open(self)
	if err != nil {
		return err
	}
	defer private.Close()
	enter := func(f *os.File) error {
		if _, _, e := syscall.RawSyscall(sysSetns, f.Fd(), syscall.CLONE_NEWNET, 0); e != 0 {
			return fmt.Errorf("setns: %w", e)
		}
		return nil
	}
	if err := enter(home); err != nil {
		return err
	}
	if err := moveLink(index, int(private.Fd())); err != nil {
		return fmt.Errorf("move %s: %w", name, err)
	}
	if err := enter(private); err != nil {
		return err
	}
	mountErr := func() error {
		if err := linkUp("lo"); err != nil {
			return err
		}
		if err := setAddress(name, ip.To4(), subnet.Mask); err != nil {
			return fmt.Errorf("address on %s: %w", name, err)
		}
		if err := linkUp(name); err != nil {
			return err
		}
		options := fmt.Sprintf("vers=%s,proto=tcp,hard,addr=%s,clientaddr=%s", version, server, ip)
		var err error
		for i := 0; i < 15; i++ { // the link may take a moment to carry traffic
			if err = syscall.Mount(server.String()+":"+s.Export, dir, "nfs4", 0, options); err == nil {
				return nil
			}
			time.Sleep(time.Second)
		}
		return fmt.Errorf("mount %s:%s: %w", server, s.Export, err)
	}()
	if err := enter(home); err != nil {
		return err
	}
	runtime.UnlockOSThread()
	return mountErr
}
