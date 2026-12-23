//! Shared core of the Nemo Windows and Linux clients.
//!
//! Everything here is OS-neutral and runs on any machine: the wire protocol,
//! the session, the command grammar and event planning, the safety and
//! privacy rules, and fake OS backends. The `nemo-windows` and
//! `nemo-linux` crates add the real capture, accessibility and input
//! backends behind the traits in [`backend`].

pub mod backend;
pub mod fakes;
pub mod lines;
pub mod media;
pub mod plan;
pub mod privacy;
pub use nemo_protocol as protocol;
pub mod runner;
pub mod safety;
pub mod session;
pub mod transport;

pub use session::{Client, ClientConfig};
