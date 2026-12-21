import os
import struct
import threading
import time
from time import sleep
from typing import Any, Callable, Optional, Union

import numpy as np  # noqa: F401  (scrcpy 原版依赖，帧数据以 numpy 数组形式回调)
from adbutils import AdbDevice, AdbError, Network, adb
from av.codec import CodecContext
from av.error import InvalidDataError

from .const import EVENT_DISCONNECT, EVENT_FRAME, EVENT_INIT, LOCK_SCREEN_ORIENTATION_UNLOCKED
from .control import ControlSender


class Client:
    def __init__(self, device: Optional[Union[AdbDevice, str]] = None, max_width: int = 0, bitrate: int = 8000000,
                 max_fps: int = 0, flip: bool = False, block_frame: bool = False, stay_awake: bool = False,
                 lock_screen_orientation: int = LOCK_SCREEN_ORIENTATION_UNLOCKED, connection_timeout: int = 3000,
                 encoder_name: Optional[str] = None, codec_name: Optional[str] = None) -> None:
        """
        Create a scrcpy client, this client won't be started until you call the start function

        Args:
            device: Android device, select first one if none, from serial if str
            max_width: frame width that will be broadcast from android server
            bitrate: bitrate
            max_fps: maximum fps, 0 means not limited (supported after android 10)
            flip: flip the video
            block_frame: only return nonempty frames
            stay_awake: keep Android device awake
            lock_screen_orientation: lock screen orientation, LOCK_SCREEN_ORIENTATION_*
            connection_timeout: timeout for connection, unit is ms
            encoder_name: encoder name, enum: [OMX.google.h264.encoder, OMX.qcom.video.encoder.avc, c2.qti.avc.encoder, c2.android.avc.encoder], default is None (Auto)
            codec_name: codec name, enum: [h264, h265, av1], default is None (Auto)
        """
        assert max_width >= 0, 'max_width must be greater than or equal to 0'
        assert bitrate >= 0, 'bitrate must be greater than or equal to 0'
        assert max_fps >= 0, 'max_fps must be greater than or equal to 0'
        assert -1 <= lock_screen_orientation <= 3, 'lock_screen_orientation must be LOCK_SCREEN_ORIENTATION_*'
        assert connection_timeout >= 0, 'connection_timeout must be greater than or equal to 0'
        assert encoder_name in (None, 'OMX.google.h264.encoder', 'OMX.qcom.video.encoder.avc', 'c2.qti.avc.encoder',
                                'c2.android.avc.encoder')
        assert codec_name in (None, 'h264', 'h265', 'av1')
        self.flip = flip
        self.max_width = max_width
        self.bitrate = bitrate
        self.max_fps = max_fps
        self.block_frame = block_frame
        self.stay_awake = stay_awake
        self.lock_screen_orientation = lock_screen_orientation
        self.connection_timeout = connection_timeout
        self.encoder_name = encoder_name
        self.codec_name = codec_name
        if device is None:
            device = adb.device_list()[0]
        elif isinstance(device, str):
            device = adb.device(serial=device)
        self.device = device
        self.listeners = dict(frame=[], init=[], disconnect=[])
        self.last_frame = None
        self.resolution = None
        self.device_name = None
        self.control = ControlSender(self)
        self.alive = False
        self.__server_stream = None
        self.__video_socket = None
        self.control_socket = None
        self.control_socket_lock = threading.Lock()
        self.stream_loop_thread = None

    @staticmethod
    def _recv_exact(sock, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError('Unexpected EOF while reading scrcpy header')
            buf.extend(chunk)
        return bytes(buf)

    @staticmethod
    def _parse_video_header(first4: bytes, read_more) -> tuple:
        """兼容 scrcpy 2.x 12 字节视频头（4B codec_id + 4B width + 4B height）与旧版 4 字节头（>HH）"""
        if first4 in (b'h264', b'h265', b'av01'):
            wh = read_more(8)
            return struct.unpack('>II', wh)
        return struct.unpack('>HH', first4)

    def __init_server_connection(self):
        '''
        Connect to android server, there will be two sockets, video and control socket.
        This method will set: video_socket, control_socket, resolution variables
        '''
        for _ in range(self.connection_timeout // 100):
            try:
                self.__video_socket = self.device.create_connection(Network.LOCAL_ABSTRACT, 'scrcpy')
                break
            except AdbError:
                sleep(0.1)
        else:
            raise ConnectionError('Failed to connect scrcpy-server after 3 seconds')

        dummy_byte = self._recv_exact(self.__video_socket, 1)
        if not len(dummy_byte) or dummy_byte != b'\x00':
            raise ConnectionError('Did not receive Dummy Byte!')
        self.control_socket = self.device.create_connection(Network.LOCAL_ABSTRACT, 'scrcpy')
        self.device_name = self._recv_exact(self.__video_socket, 64).decode('utf-8', errors='ignore').rstrip('\x00')
        if not len(self.device_name):
            raise ConnectionError('Did not receive Device Name!')
        first4 = self._recv_exact(self.__video_socket, 4)
        self.resolution = self._parse_video_header(first4, lambda n: self._recv_exact(self.__video_socket, n))
        self.__video_socket.setblocking(False)

    def __deploy_server(self, force_google_encoder: bool = True):
        '''
        Deploy server to android device
        '''
        jar_name = 'scrcpy-server.jar'
        jar_path = os.path.join(os.path.abspath(os.path.dirname(__file__)), jar_name)
        self.device.sync.push(jar_path, f'/data/local/tmp/{jar_name}')
        commands = [f'CLASSPATH=/data/local/tmp/{jar_name}', 'app_process', '/', 'com.genymobile.scrcpy.Server', '2.4',
                    'log_level=info', f'max_size={self.max_width}', f'max_fps={self.max_fps}',
                    f'video_bit_rate={self.bitrate}',
                    f'video_codec={self.codec_name}' if self.codec_name else 'video_codec=h264',
                    'tunnel_forward=true', 'send_frame_meta=false', 'control=true', 'audio=false',
                    'show_touches=false', 'stay_awake=false', 'power_off_on_close=false', 'clipboard_autosync=false']
        if self.encoder_name:
            commands.append(f'video_encoder={self.encoder_name}')
        elif force_google_encoder:
            commands.append('video_encoder=OMX.google.h264.encoder')
        self.__server_stream = self.device.shell(commands, stream=True)
        self.__server_stream.read(10)

    def start(self, threaded: bool = False, daemon_threaded: bool = False) -> None:
        '''
        Start listening video stream

        Args:
            threaded: Run stream loop in a different thread to avoid blocking
            daemon_threaded: Run stream loop in a daemon thread to avoid blocking
        '''
        assert self.alive is False
        try:
            self.__deploy_server(force_google_encoder=(self.encoder_name is None))
            self.__init_server_connection()
        except ConnectionError:
            if self.encoder_name is not None:
                raise
            # 部分雷电 / Android 12+ 镜像没有 OMX.google.h264.encoder，回退为服务端自动选择编码器
            self.stop()
            self.__deploy_server(force_google_encoder=False)
            self.__init_server_connection()
        self.alive = True
        self.__send_to_listeners(EVENT_INIT)
        if threaded or daemon_threaded:
            self.stream_loop_thread = threading.Thread(target=self.__stream_loop, daemon=daemon_threaded)
            self.stream_loop_thread.start()
        else:
            self.__stream_loop()

    def stop(self):
        '''
        Stop listening (both threaded and blocked)
        '''
        self.alive = False
        if self.__server_stream is not None:
            try:
                self.__server_stream.close()
            except Exception:
                pass
        if self.control_socket is not None:
            try:
                self.control_socket.close()
            except Exception:
                pass
        if self.__video_socket is not None:
            try:
                self.__video_socket.close()
            except Exception:
                pass

    def __stream_loop(self):
        '''
        Core loop for video parsing
        '''
        codec = CodecContext.create('h264', 'r')
        while self.alive:
            try:
                raw_data = self.__video_socket.recv(65536)
                if raw_data == b'':
                    raise ConnectionError('Video stream is disconnected')
                packets = codec.parse(raw_data)
                for packet in packets:
                    frames = codec.decode(packet)
                    for frame in frames:
                        frame = frame.to_ndarray(format='bgr24')
                        if self.flip:
                            frame = frame[:, ::-1, :]
                        self.last_frame = frame
                        self.resolution = (frame.shape[1], frame.shape[0])
                        self.__send_to_listeners(EVENT_FRAME, frame)
            except (BlockingIOError, InvalidDataError):
                time.sleep(0.01)
                if not self.block_frame:
                    self.__send_to_listeners(EVENT_FRAME, None)
            except (ConnectionError, OSError) as e:
                if self.alive:
                    self.__send_to_listeners(EVENT_DISCONNECT)
                    self.stop()
                    raise e

    def add_listener(self, cls: str, listener: Callable[..., Any]) -> None:
        '''
        Add a video listener

        Args:
            cls: Listener category, support: init, frame
            listener: A function to receive frame np.ndarray
        '''
        self.listeners[cls].append(listener)

    def remove_listener(self, cls: str, listener: Callable[..., Any]) -> None:
        '''
        Remove a video listener

        Args:
            cls: Listener category, support: init, frame
            listener: A function to receive frame np.ndarray
        '''
        self.listeners[cls].remove(listener)

    def __send_to_listeners(self, cls: str, *args: Any, **kwargs: Any) -> None:
        '''
        Send event to listeners

        Args:
            cls: Listener type
            *args: Other arguments
            *kwargs: Other arguments
        '''
        for listener in self.listeners[cls]:
            listener(*args, **kwargs)
