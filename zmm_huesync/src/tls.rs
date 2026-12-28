//! Trust in the box: its certificate must chain to Philips' own root for sync
//! boxes, and its common name must be the id of the box ZMM paired with.

use std::sync::{Arc, Mutex};

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::client::verify_server_cert_signed_by_trust_anchor;
use rustls::crypto::{ring, verify_tls12_signature, verify_tls13_signature, CryptoProvider};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::server::ParsedCertificate;
use rustls::{
    CertificateError, ClientConfig, DigitallySignedStruct, Error, RootCertStore, SignatureScheme,
};
use x509_parser::prelude::{FromDer, X509Certificate};

const ROOT_HSB: &str = include_str!("root-hsb.pem");

#[derive(Debug)]
pub struct BoxVerifier {
    provider: Arc<CryptoProvider>,
    roots: RootCertStore,
    /// None only while adding a box whose id isn't known yet.
    expected: Option<String>,
    seen: Mutex<Option<String>>,
    refused: Mutex<Option<String>>,
}

impl BoxVerifier {
    /// The id on the certificate last accepted.
    pub fn box_id(&self) -> Option<String> {
        self.seen.lock().unwrap().clone()
    }

    /// Why the last certificate was refused, once.
    pub fn take_refusal(&self) -> Option<String> {
        self.refused.lock().unwrap().take()
    }

    fn refuse(&self, why: String, error: Error) -> Error {
        *self.refused.lock().unwrap() = Some(why);
        error
    }
}

fn common_name(der: &[u8]) -> Option<String> {
    let (_, cert) = X509Certificate::from_der(der).ok()?;
    let mut names = cert.subject().iter_common_name();
    let name = names.next()?.as_str().ok()?.to_string();
    // Two names would leave it open which one was meant.
    names.next().is_none().then_some(name)
}

impl ServerCertVerifier for BoxVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, Error> {
        let chain = ParsedCertificate::try_from(end_entity).and_then(|cert| {
            verify_server_cert_signed_by_trust_anchor(
                &cert,
                &self.roots,
                intermediates,
                now,
                self.provider.signature_verification_algorithms.all,
            )
        });
        if let Err(e) = chain {
            return Err(self.refuse("it isn't a Philips Hue sync box".into(), e));
        }
        let bad_name = || Error::InvalidCertificate(CertificateError::NotValidForName);
        let Some(name) = common_name(end_entity) else {
            return Err(self.refuse("its certificate doesn't say which box it is".into(), bad_name()));
        };
        if let Some(id) = &self.expected {
            if !id.eq_ignore_ascii_case(&name) {
                return Err(self.refuse(format!("it is a different sync box ({name})"), bad_name()));
            }
        }
        *self.seen.lock().unwrap() = Some(name);
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        verify_tls12_signature(message, cert, dss, &self.provider.signature_verification_algorithms)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        verify_tls13_signature(message, cert, dss, &self.provider.signature_verification_algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.provider.signature_verification_algorithms.supported_schemes()
    }
}

/// `root_pem` replaces Philips' root; only the tests' stand-in box has another.
pub fn config(
    expected: Option<String>,
    root_pem: Option<&str>,
) -> Result<(Arc<ClientConfig>, Arc<BoxVerifier>), String> {
    let mut roots = RootCertStore::empty();
    let root = CertificateDer::from_pem_slice(root_pem.unwrap_or(ROOT_HSB).as_bytes())
        .map_err(|e| format!("root certificate: {e}"))?;
    roots.add(root).map_err(|e| format!("root certificate: {e}"))?;
    // Deprecated for lacking post-quantum key exchange, which no sync box offers.
    #[allow(deprecated)]
    let provider = Arc::new(ring::default_provider());
    let verifier = Arc::new(BoxVerifier {
        provider: provider.clone(),
        roots,
        expected,
        seen: Mutex::new(None),
        refused: Mutex::new(None),
    });
    let config = ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|e| e.to_string())?
        .dangerous()
        .with_custom_certificate_verifier(verifier.clone())
        .with_no_client_auth();
    Ok((Arc::new(config), verifier))
}
