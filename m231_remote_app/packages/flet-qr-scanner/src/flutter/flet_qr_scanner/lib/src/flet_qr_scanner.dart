import 'package:flet/flet.dart';
import 'package:flutter/material.dart';
import 'package:mobile_scanner/mobile_scanner.dart';

class FletQrScannerControl extends StatefulWidget {
  final Control control;

  const FletQrScannerControl({
    super.key,
    required this.control,
  });

  @override
  State<FletQrScannerControl> createState() => _FletQrScannerControlState();
}

class _FletQrScannerControlState extends State<FletQrScannerControl> {
  late final MobileScannerController _scannerController;
  bool _reportedScan = false;

  @override
  void initState() {
    super.initState();
    _scannerController = MobileScannerController(
      autoStart: false,
      detectionSpeed: DetectionSpeed.normal,
      formats: const [BarcodeFormat.qrCode],
    );
  }

  @override
  void dispose() {
    _scannerController.dispose();
    super.dispose();
  }

  Future<void> _startIfNeeded(bool active) async {
    if (!active || _scannerController.value.isRunning) return;
    try {
      await _scannerController.start();
    } on MobileScannerException catch (error) {
      widget.control.triggerEvent(
        "error",
        error.errorDetails?.message ?? error.toString(),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    final active = widget.control.getBool("active", true);
    final torchEnabled = widget.control.getBool("torch_enabled", false);
    if (torchEnabled != _scannerController.torchEnabled) {
      _scannerController.toggleTorch();
    }
    _reportedScan = false;
    _startIfNeeded(active ?? false);

    final scanner = MobileScanner(
      controller: _scannerController,
      onDetect: (capture) {
        if (_reportedScan) return;
        for (final barcode in capture.barcodes) {
          final value = barcode.rawValue;
          if (value != null && value.isNotEmpty) {
            _reportedScan = true;
            widget.control.triggerEvent("scan", value);
            _scannerController.stop();
            break;
          }
        }
      },
      errorBuilder: (context, error) {
        widget.control.triggerEvent(
          "error",
          error.errorDetails?.message ?? error.toString(),
        );
        return Center(
          child: Text(
            "Não foi possível acessar a câmera.",
            style: Theme.of(context).textTheme.bodyMedium,
            textAlign: TextAlign.center,
          ),
        );
      },
    );

    return LayoutControl(control: widget.control, child: scanner);
  }
}
