#![cfg(cosmo)]
#![allow(non_camel_case_types, unused)]

unsafe extern "C" {
    #[link_name = "__xpg_strerror_r"]
    fn xpg_strerror_r(errnum: i32, buf: *mut u8, buflen: usize) -> i32;
}

fn probe(v: i32) {
    let mut buf = [0u8; 128];
    let r = unsafe { xpg_strerror_r(v, buf.as_mut_ptr(), buf.len()) };
    println!("xpg({v}) = {r} : {}", String::from_utf8_lossy(&buf[..30]));
}

fn main() {
    for v in [-1i32, 0, 1, 2, 12, 40, 60, 84, 90, 119, 120, 121, 122, 123, 124, 125, 126, 127, 128, 129, 130, 131, 132, 133, 134, 135, 200, 255, 256, 1000, 4095, 4096, 10093, 10094, 10095, 10096, 11001, 11002, 11003, 11004, 11005, 65535, 100000, 0x40000000, 0x7fffffff, -2147483648i32] {
        probe(v);
    }
}
