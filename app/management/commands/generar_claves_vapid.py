"""
Comando de gestión para generar un par de claves VAPID (P-256 base64url)
para Web Push en Monitores / Seguimiento de Turnos QR.
Uso: python manage.py generar_claves_vapid
"""
import base64
from cryptography.hazmat.primitives import serialization
from django.core.management.base import BaseCommand
from py_vapid import Vapid


class Command(BaseCommand):
    help = "Genera un par de claves VAPID (VAPID_PUBLIC_KEY y VAPID_PRIVATE_KEY) listas para .env."

    def handle(self, *args, **options):
        vapid = Vapid()
        vapid.generate_keys()

        raw_pub = vapid.public_key.public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        raw_priv = vapid.private_key.private_numbers().private_value.to_bytes(32, 'big')

        pub_b64 = base64.urlsafe_b64encode(raw_pub).rstrip(b'=').decode('ascii')
        priv_b64 = base64.urlsafe_b64encode(raw_priv).rstrip(b'=').decode('ascii')

        self.stdout.write(self.style.SUCCESS("Claves VAPID generadas exitosamente:\n"))
        self.stdout.write(f"VAPID_PUBLIC_KEY={pub_b64}")
        self.stdout.write(f"VAPID_PRIVATE_KEY={priv_b64}")
        self.stdout.write("VAPID_SUBJECT=mailto:sgtp@hospital.local")
