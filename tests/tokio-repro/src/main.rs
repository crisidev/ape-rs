use std::os::raw::c_void;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

fn raw_poll_tests() {
    unsafe {
        eprintln!("P1: pipe2(O_NONBLOCK|O_CLOEXEC linux 0x80800)");
        let mut fds = [0i32; 2];
        let pr = libc::pipe2(fds.as_mut_ptr(), 0x80800);
        eprintln!("P1: pipe2 rc={} fds={},{}", pr, fds[0], fds[1]);

        eprintln!("P2: write 1 byte");
        let b = b"x";
        let wr = libc::write(fds[1], b.as_ptr() as *const libc::c_void, 1);
        eprintln!("P2: write rc={}", wr);

        eprintln!("P3: poll(fds=1, timeout=1000) events=POLLIN(1)");
        let mut pfd = libc::pollfd {
            fd: fds[0],
            events: 1,
            revents: 0,
        };
        let r = libc::poll(&mut pfd, 1, 1000);
        eprintln!("P3: poll rc={} revents={:#x}", r, pfd.revents);

        eprintln!("P4: poll timeout=0 empty readiness");
        let mut rb = [0u8; 1];
        libc::read(fds[0], rb.as_mut_ptr() as *mut libc::c_void, 1);
        let mut pfd2 = libc::pollfd {
            fd: fds[0],
            events: 1,
            revents: 0,
        };
        let r2 = libc::poll(&mut pfd2, 1, 0);
        eprintln!("P4: poll rc={} revents={:#x}", r2, pfd2.revents);
        eprintln!("P5: raw poll tests done");

        eprintln!("P6: blocking poll(-1) woken by helper thread");
        let mut fds2 = [0i32; 2];
        assert_eq!(libc::pipe2(fds2.as_mut_ptr(), 0x80800), 0);
        let wfd = fds2[1];
        let h = std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(100));
            let b = b"w";
            unsafe { libc::write(wfd, b.as_ptr() as *const libc::c_void, 1) };
        });
        let mut pfd3 = libc::pollfd {
            fd: fds2[0],
            events: 1,
            revents: 0,
        };
        let r3 = libc::poll(&mut pfd3, 1, -1);
        h.join().unwrap();
        eprintln!("P6: poll rc={} revents={:#x}", r3, pfd3.revents);

        eprintln!("P7: TCP connect + poll POLLOUT (sync)");
        let s = libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0);
        eprintln!("P7: socket fd={}", s);
        let nb: libc::c_int = 1;
        libc::fcntl(s, libc::F_SETFL, nb); // O_NONBLOCK via F_SETFL=1? test raw
        let mut addr: libc::sockaddr_in = std::mem::zeroed();
        addr.sin_family = libc::AF_INET as libc::sa_family_t;
        addr.sin_port = u16::to_be(18923);
        addr.sin_addr.s_addr = u32::from_le_bytes([127, 0, 0, 1]);
        let cr = libc::connect(
            s,
            &addr as *const _ as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        );
        let en = std::io::Error::last_os_error();
        eprintln!("P7: connect rc={} err={}", cr, en);
        let mut pfd4 = libc::pollfd {
            fd: s,
            events: 0x0004 | 0x0001, // POLLOUT|POLLIN
            revents: 0,
        };
        let r4 = libc::poll(&mut pfd4, 1, 2000);
        eprintln!("P7: poll rc={} revents={:#x}", r4, pfd4.revents);
        eprintln!("P8: all raw tests done");
    }
}

fn manual_connect_test() {
    eprintln!("M0: std blocking TcpStream::connect");
    match std::net::TcpStream::connect("127.0.0.1:18923") {
        Ok(_) => eprintln!("M0: std blocking connect OK"),
        Err(e) => eprintln!("M0: std blocking connect ERR {:?}", e),
    }
    unsafe {
        eprintln!("M1: nonblocking socket dance");
        let s = libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0);
        // Proper Linux constants: F_SETFL=4, O_NONBLOCK=0x800
        let fl = libc::fcntl(s, 4, 0x800i32 | libc::O_RDONLY);
        eprintln!("M1: fcntl F_SETFL rc={} (getfl would follow)", fl);
        let mut addr: libc::sockaddr_in = std::mem::zeroed();
        addr.sin_family = libc::AF_INET as libc::sa_family_t;
        addr.sin_port = u16::to_be(18923);
        addr.sin_addr.s_addr = u32::from_le_bytes([127, 0, 0, 1]);
        let cr = libc::connect(
            s,
            &addr as *const _ as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        );
        eprintln!("M1: connect#1 rc={} err={}", cr, std::io::Error::last_os_error());
        for i in 0..6 {
            let mut pfd = libc::pollfd {
                fd: s,
                events: 0x0004 | 0x0001,
                revents: 0,
            };
            let r = libc::poll(&mut pfd, 1, 500);
            let mut soerr: libc::c_int = 0;
            let mut sl = std::mem::size_of::<libc::c_int>() as libc::socklen_t;
            let g = libc::getsockopt(
                s,
                libc::SOL_SOCKET,
                libc::SO_ERROR,
                &mut soerr as *mut _ as *mut libc::c_void,
                &mut sl,
            );
            eprintln!(
                "M1: poll#{} rc={} revents={:#x} so_error rc={} val={}",
                i, r, pfd.revents, g, soerr
            );
            if soerr == 0 && r > 0 {
                break;
            }
        }
        let mut buf = b"GET / HTTP/1.0\r\n\r\n".to_vec();
        let wr = libc::send(s, buf.as_mut_ptr() as *const libc::c_void, buf.len(), 0);
        eprintln!("M1: send rc={} err={}", wr, std::io::Error::last_os_error());
        let mut rb = [0u8; 128];
        let rr = libc::recv(s, rb.as_mut_ptr() as *mut libc::c_void, 128, 0);
        eprintln!(
            "M1: recv rc={} data={:?}",
            rr,
            String::from_utf8_lossy(&rb[..(rr.max(0) as usize).min(40)])
        );
        libc::close(s);
        eprintln!("M2: manual connect test done");

        eprintln!("M3: connect + sleep + re-connect + select");
        let s2 = libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0);
        libc::fcntl(s2, 4, 0x800i32);
        let cr2 = libc::connect(
            s2,
            &addr as *const _ as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        );
        eprintln!("M3: connect#1 rc={} err={}", cr2, std::io::Error::last_os_error());
        std::thread::sleep(std::time::Duration::from_millis(300));
        let cr3 = libc::connect(
            s2,
            &addr as *const _ as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        );
        eprintln!("M3: connect#2(after 300ms) rc={} err={}", cr3, std::io::Error::last_os_error());
        let mut rfds: libc::fd_set = std::mem::zeroed();
        let mut wfds: libc::fd_set = std::mem::zeroed();
        let mut efds: libc::fd_set = std::mem::zeroed();
        libc::FD_SET(s2, &mut rfds);
        libc::FD_SET(s2, &mut wfds);
        libc::FD_SET(s2, &mut efds);
        let mut tv = libc::timeval { tv_sec: 2, tv_usec: 0 };
        let sr = libc::select(
            s2 + 1,
            &mut rfds,
            &mut wfds,
            &mut efds,
            &mut tv,
        );
        eprintln!(
            "M3: select rc={} readable={} writable={} except={}",
            sr,
            libc::FD_ISSET(s2, &mut rfds),
            libc::FD_ISSET(s2, &mut wfds),
            libc::FD_ISSET(s2, &mut efds)
        );
        libc::close(s2);
        eprintln!("M4: done");

        eprintln!("M5: cosmo runtime consts");
        extern "C" {
            #[link_name = "F_SETFL"]
            static C_F_SETFL: i32;
            #[link_name = "F_GETFL"]
            static C_F_GETFL: i32;
            #[link_name = "F_SETFD"]
            static C_F_SETFD: i32;
            #[link_name = "O_NONBLOCK"]
            static C_O_NONBLOCK: u32;
            #[link_name = "O_CLOEXEC"]
            static C_O_CLOEXEC: u32;
            #[link_name = "FIONBIO"]
            static C_FIONBIO: u32;
            #[link_name = "SOL_SOCKET"]
            static C_SOL_SOCKET: i32;
            #[link_name = "SO_ERROR"]
            static C_SO_ERROR: i32;
            #[link_name = "EINPROGRESS"]
            static C_EINPROGRESS: i32;
            #[link_name = "EALREADY"]
            static C_EALREADY: i32;
            #[link_name = "EISCONN"]
            static C_EISCONN: i32;
        }
        eprintln!(
            "M5: F_SETFL={} F_GETFL={} F_SETFD={} O_NONBLOCK={:#x} O_CLOEXEC={:#x}",
            C_F_SETFL, C_F_GETFL, C_F_SETFD, C_O_NONBLOCK, C_O_CLOEXEC
        );
        eprintln!(
            "M5: FIONBIO={:#x} SOL_SOCKET={} SO_ERROR={}",
            C_FIONBIO, C_SOL_SOCKET, C_SO_ERROR
        );
        eprintln!(
            "M5: EINPROGRESS={} EALREADY={} EISCONN={}",
            C_EINPROGRESS, C_EALREADY, C_EISCONN
        );
        eprintln!("M6: long-poll nb connect (10s) — check netstat externally");
        let s3 = libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0);
        libc::fcntl(s3, 4, 0x800i32);
        let cr4 = libc::connect(
            s3,
            &addr as *const _ as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        );
        eprintln!("M6: connect rc={} err={}", cr4, std::io::Error::last_os_error());
        let mut pfd5 = libc::pollfd {
            fd: s3,
            events: 0x0004,
            revents: 0,
        };
        let r5 = libc::poll(&mut pfd5, 1, 10000);
        eprintln!("M6: poll rc={} revents={:#x}", r5, pfd5.revents);
        libc::close(s3);
        eprintln!("M6: done");
    }
}

unsafe extern "C" {
    fn ShowCrashReports();
}

fn main() {
    unsafe { ShowCrashReports(); }
    if std::env::var("NO_RAW").is_err() {
        raw_poll_tests();
    }
    manual_connect_test();
    eprintln!("A: building runtime");
    let mode = std::env::var("RT_MODE").unwrap_or_else(|_| "multi".into());
    eprintln!("A: mode={}", mode);
    if mode == "current" {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        eprintln!("B: runtime up");
        rt.block_on(async {
            eprintln!("C: connecting");
            let mut s = tokio::net::TcpStream::connect("127.0.0.1:18923")
                .await
                .expect("connect");
            eprintln!("D: connected");
            s.write_all(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                .await
                .expect("write");
            eprintln!("E: written");
            let mut buf = vec![0u8; 4096];
            let n = s.read(&mut buf).await.expect("read");
            eprintln!(
                "F: read {} bytes: {:?}",
                n,
                String::from_utf8_lossy(&buf[..n.min(80)])
            );
        });
        eprintln!("G: done");
        return;
    }
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
        .unwrap();
    eprintln!("B: runtime up");
    let fut = async {
        eprintln!("C: connecting");
        let mut s = tokio::net::TcpStream::connect("127.0.0.1:18923")
            .await
            .expect("connect");
        eprintln!("D: connected");
        s.write_all(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            .await
            .expect("write");
        eprintln!("E: written");
        let mut buf = vec![0u8; 4096];
        let n = s.read(&mut buf).await.expect("read");
        eprintln!(
            "F: read {} bytes: {:?}",
            n,
            String::from_utf8_lossy(&buf[..n.min(80)])
        );
    };
    if mode == "spawn" {
        rt.spawn(fut);
        std::thread::sleep(std::time::Duration::from_secs(5));
        eprintln!("G: done (spawn)");
    } else {
        rt.block_on(fut);
        eprintln!("G: done");
    }
}
