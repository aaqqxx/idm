package download

import (
	"crypto/aes"
	"crypto/cipher"
	"encoding/binary"
	"fmt"
)

// NewAES128CBC returns a CBC decryptor for a 16-byte HLS key. Segments are
// padded per PKCS#7, so callers should trim the padding after decryption.
func NewAES128CBC(key []byte) (cipher.BlockMode, error) {
	if len(key) != 16 {
		return nil, fmt.Errorf("hls: AES-128 key must be 16 bytes, got %d", len(key))
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, fmt.Errorf("hls: create cipher: %w", err)
	}
	return cipher.NewCBCDecrypter(block, make([]byte, aes.BlockSize)), nil
}

// DecryptHLSSegmentAES128 decrypts one media segment in place using AES-128-CBC
// with an explicit IV. When iv is nil the IV is derived from the media sequence
// number, which is what the HLS spec mandates.
func DecryptHLSSegmentAES128(data, key, iv []byte, sequence int) ([]byte, error) {
	if len(key) != 16 {
		return nil, fmt.Errorf("hls: AES-128 key must be 16 bytes, got %d", len(key))
	}
	if len(data) == 0 {
		return data, nil
	}
	if len(data)%aes.BlockSize != 0 {
		return nil, fmt.Errorf("hls: ciphertext length %d is not a multiple of %d", len(data), aes.BlockSize)
	}

	if iv == nil {
		iv = make([]byte, aes.BlockSize)
		binary.BigEndian.PutUint64(iv[8:], uint64(sequence))
	}
	if len(iv) != aes.BlockSize {
		return nil, fmt.Errorf("hls: IV must be %d bytes, got %d", aes.BlockSize, len(iv))
	}

	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, fmt.Errorf("hls: create cipher: %w", err)
	}

	out := make([]byte, len(data))
	cipher.NewCBCDecrypter(block, iv).CryptBlocks(out, data)
	return trimPKCS7(out), nil
}

// trimPKCS7 removes PKCS#7 padding. Invalid padding is returned unchanged,
// because some encoders omit padding on the final block.
func trimPKCS7(b []byte) []byte {
	if len(b) == 0 {
		return b
	}
	pad := int(b[len(b)-1])
	if pad <= 0 || pad > aes.BlockSize || pad > len(b) {
		return b
	}
	for _, c := range b[len(b)-pad:] {
		if int(c) != pad {
			return b
		}
	}
	return b[:len(b)-pad]
}
