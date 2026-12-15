"""
이미지 매칭을 위한 모듈
OpenCV를 사용하여 화면에서 이미지 찾기
"""
import os
import json
import threading
from collections import OrderedDict
from pathlib import Path
import cv2
import numpy as np
from typing import Optional, Tuple, List
import logging
from .shop_debug import debug_timed

# libpng 경고 메시지 숨기기
os.environ['OPENCV_LOG_LEVEL'] = 'ERROR'

logger = logging.getLogger(__name__)


def matching_failure_guidance(score: float) -> str:
    """A best match alone cannot establish that the requested item is present."""
    if score < 0.70:
        return (
            "매칭 신뢰도가 낮아 임계값 하향을 권장하지 않습니다. "
            "대상 아이템이 현재 화면에 완전히 보이는지, 팝업에 가려지지 않았는지 확인하세요. "
            "화면 해상도와 DPI, 템플릿의 아이콘 크기·모양도 확인하세요."
        )
    return (
        "최대 매칭 점수만으로 적정 임계값을 결정할 수 없습니다. "
        "저장된 화면과 템플릿을 비교하고 대상 아이템이 없는 화면에서도 "
        "오인식하지 않는지 확인한 후 임계값을 조정하세요."
    )


def detect_clipped_black_edge(image, strip_px: int = 60) -> Optional[str]:
    """Detect pure-black edge strips caused by an off-screen clipped window."""
    if image is None or getattr(image, "ndim", 0) != 3 or min(image.shape[:2]) < strip_px * 2:
        return None
    if float(image.mean()) < 12.0:
        return None
    edges = (
        ("right", image[:, -strip_px:]),
        ("left", image[:, :strip_px]),
        ("bottom", image[-strip_px:, :]),
        ("top", image[:strip_px, :]),
    )
    for side, strip in edges:
        if int(strip.max()) == 0:
            return side
    return None


def read_image(path: str, flags: int = cv2.IMREAD_COLOR):
    """Read an image from paths that may contain non-ASCII characters."""
    try:
        data = np.fromfile(os.fspath(path), dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, flags)
    except Exception as e:
        logger.error(f"이미지 파일 읽기 중 오류: {path} - {e}")
        return None


class ImageMatcher:
    """화면에서 이미지를 찾는 클래스"""
    
    def __init__(self, threshold: float = 0.8, template_cache_bytes: int = 16 * 1024 * 1024):
        """
        Args:
            threshold: 이미지 매칭 임계값 (0.0 ~ 1.0)
        """
        self.threshold = threshold
        self._template_cache = OrderedDict()
        self._template_cache_bytes = max(0, template_cache_bytes)
        self._cached_bytes = 0
        self._template_lock = threading.RLock()

    @staticmethod
    def _file_signature(path):
        stat = os.stat(path)
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    @classmethod
    def _template_signature(cls, path):
        mask_path = Path(path).with_name('template_masks.json')
        return (cls._file_signature(path),
                cls._file_signature(mask_path) if mask_path.exists() else None)

    @staticmethod
    def _load_template(path):
        image = read_image(path, cv2.IMREAD_UNCHANGED)
        if image is None:
            return None
        if image.ndim == 2:
            image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        alpha = image[:, :, 3].copy() if image.shape[2] == 4 else None
        image = np.ascontiguousarray(image[:, :, :3])
        mask_path = Path(path).with_name('template_masks.json')
        definitions = (json.loads(mask_path.read_text(encoding='utf-8'))
                       if mask_path.exists() else {})
        definition = definitions.get(Path(path).name)
        if definition is None:
            if alpha is not None and np.any(alpha != 255):
                if not np.any(alpha):
                    raise ValueError(f'Empty template mask: {path}')
                return np.dstack((image, np.where(alpha > 0, 255, 0).astype(np.uint8)))
            return image
        height, width = image.shape[:2]
        if definition['size'] != [width, height]:
            raise ValueError(f'Template mask size mismatch: {path}')
        mask = (np.where(alpha > 0, 255, 0).astype(np.uint8) if alpha is not None
                else np.full((height, width), 255, dtype=np.uint8))
        for x, y, w, h in definition['exclude']:
            if min(x, y) < 0 or min(w, h) <= 0 or x + w > width or y + h > height:
                raise ValueError(f'Invalid template mask rectangle: {path}')
            mask[y:y+h, x:x+w] = 0
        if not np.any(mask):
            raise ValueError(f'Empty template mask: {path}')
        return np.dstack((image, mask))

    @staticmethod
    def match_template(screen, template, *, shape_only=False):
        if shape_only:
            gray = cv2.cvtColor(screen[:, :, :3], cv2.COLOR_BGR2GRAY)
            reference = cv2.cvtColor(template[:, :, :3], cv2.COLOR_BGR2GRAY)
            mask = np.ascontiguousarray(template[:, :, 3]) if template.shape[2] == 4 else None
            scores = cv2.matchTemplate(gray, reference, cv2.TM_CCOEFF_NORMED, mask=mask)
            return np.nan_to_num(scores, nan=-1., posinf=-1., neginf=-1.)
        if template.shape[2] == 3:
            return cv2.matchTemplate(screen, template, cv2.TM_CCOEFF_NORMED)
        colors = np.ascontiguousarray(template[:, :, :3])
        mask = np.ascontiguousarray(template[:, :, 3])
        # Shape alone cannot distinguish a dimmed button from an active one.
        # Keep absolute color error as a second, independent bound on the score.
        shape = cv2.matchTemplate(screen, colors, cv2.TM_CCOEFF_NORMED, mask=mask)
        shape = np.nan_to_num(shape, nan=-1.0, posinf=-1.0, neginf=-1.0)
        squared_error = cv2.matchTemplate(screen, colors, cv2.TM_SQDIFF, mask=mask)
        color = 1 - np.sqrt(np.maximum(squared_error, 0) /
                            (np.count_nonzero(mask) * 3)) / 255
        scores = np.minimum(shape, color)
        return np.nan_to_num(scores, nan=-1.0, posinf=-1.0, neginf=-1.0)

    def _discard_template(self, path):
        entry = self._template_cache.pop(path, None)
        if entry is not None:
            self._cached_bytes -= entry[1].nbytes

    def clear_template_cache(self):
        with self._template_lock:
            self._template_cache.clear()
            self._cached_bytes = 0

    def _read_template(self, path):
        if not self._template_cache_bytes:
            return self._load_template(path)
        normalized = os.path.normcase(os.path.abspath(os.fspath(path)))
        # Only immutable templates are cached. Screenshots are always re-read.
        # Serialize lookup/replacement/eviction when a matcher is shared.
        with self._template_lock:
            for _ in range(2):
                try:
                    signature = self._template_signature(normalized)
                except OSError:
                    self._discard_template(normalized)
                    return None
                entry = self._template_cache.get(normalized)
                if entry is not None and entry[0] == signature:
                    self._template_cache.move_to_end(normalized)
                    return entry[1]
                self._discard_template(normalized)
                image = self._load_template(path)
                if image is None:
                    return None
                try:
                    if self._template_signature(normalized) != signature:
                        continue  # Do not cache a file replaced during decoding.
                except OSError:
                    return None
                image.setflags(write=False)
                if image.nbytes <= self._template_cache_bytes:
                    self._template_cache[normalized] = (signature, image)
                    self._cached_bytes += image.nbytes
                    while self._cached_bytes > self._template_cache_bytes or len(self._template_cache) > 64:
                        oldest = next(iter(self._template_cache))
                        self._discard_template(oldest)
                return image
        return None

    def load_template(self, path):
        """Load the effective template, including its optional exclusion mask."""
        return self._read_template(path)
        
    @debug_timed('recognition')
    def find_image(self, screen_img_path: str, template_img_path: str, 
                   threshold: Optional[float] = None) -> Optional[Tuple[int, int, int, int]]:
        """
        화면에서 템플릿 이미지 찾기
        
        Args:
            screen_img_path: 스크린샷 이미지 경로
            template_img_path: 찾을 템플릿 이미지 경로
            threshold: 매칭 임계값 (지정하지 않으면 기본값 사용)
            
        Returns:
            이미지를 찾은 경우 (x, y, width, height), 못 찾은 경우 None
        """
        try:
            # 이미지 로드
            screen = read_image(screen_img_path, cv2.IMREAD_COLOR)
            template = self._read_template(template_img_path)
            
            if screen is None:
                logger.error(f"스크린샷 이미지를 불러올 수 없음: {screen_img_path}")
                return None
            
            if template is None:
                logger.error(f"템플릿 이미지를 불러올 수 없음: {template_img_path}")
                return None
            
            # 템플릿 매칭
            result = self.match_template(screen, template)
            min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(result)
            
            # 임계값 확인
            threshold_value = threshold if threshold is not None else self.threshold
            
            if max_val >= threshold_value:
                # 템플릿 크기
                h, w = template.shape[:2]
                x, y = max_loc
                
                logger.debug(f"이미지 발견: {template_img_path} at ({x}, {y}) - 유사도: {max_val:.2f}")
                return (x, y, w, h)
            else:
                logger.debug(f"이미지 미발견: {template_img_path} - 최대 유사도: {max_val:.2f}")
                return None
                
        except Exception as e:
            logger.error(f"이미지 매칭 중 오류: {e}")
            return None
    
    @debug_timed('recognition')
    def find_all_images(self, screen_img_path: str, template_img_path: str,
                       threshold: Optional[float] = None) -> List[Tuple[int, int, int, int]]:
        """
        화면에서 템플릿 이미지의 모든 위치 찾기
        
        Args:
            screen_img_path: 스크린샷 이미지 경로
            template_img_path: 찾을 템플릿 이미지 경로
            threshold: 매칭 임계값
            
        Returns:
            찾은 모든 위치의 리스트 [(x, y, width, height), ...]
        """
        try:
            # 이미지 로드
            screen = read_image(screen_img_path, cv2.IMREAD_COLOR)
            template = self._read_template(template_img_path)
            
            if screen is None or template is None:
                logger.error("이미지를 불러올 수 없음")
                return []
            
            # 템플릿 매칭
            result = self.match_template(screen, template)
            
            # 임계값 확인
            threshold_value = threshold if threshold is not None else self.threshold
            
            # 임계값 이상의 모든 위치 찾기
            locations = np.where(result >= threshold_value)
            
            # 템플릿 크기
            h, w = template.shape[:2]
            
            # 결과 리스트
            matches = []
            for pt in zip(*locations[::-1]):  # x, y 순서로 변환
                matches.append((pt[0], pt[1], w, h))
            
            # 중복 제거 (비최대 억제)
            matches = self._non_max_suppression(matches, 0.3)
            
            logger.debug(f"이미지 발견 개수: {len(matches)}")
            return matches
            
        except Exception as e:
            logger.error(f"이미지 매칭 중 오류: {e}")
            return []
    
    @debug_timed('recognition')
    def get_similarity(self, screen_img_path: str, template_img_path: str) -> float:
        """
        화면과 템플릿 이미지의 유사도 계산
        
        Args:
            screen_img_path: 스크린샷 이미지 경로
            template_img_path: 비교할 템플릿 이미지 경로
            
        Returns:
            유사도 (0.0 ~ 1.0), 오류 시 0.0
        """
        try:
            # 이미지 로드
            screen = read_image(screen_img_path, cv2.IMREAD_COLOR)
            template = self._read_template(template_img_path)
            
            if screen is None or template is None:
                return 0.0
            
            # 템플릿 매칭
            result = self.match_template(screen, template)
            min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(result)
            
            return float(max_val)
            
        except Exception as e:
            logger.error(f"유사도 계산 중 오류: {e}")
            return 0.0
    
    @debug_timed('recognition')
    def get_similarity_at_location(self, screen_img_path: str, template_img_path: str, 
                                    location: Tuple[int, int, int, int]) -> float:
        """
        특정 위치에서 화면과 템플릿 이미지의 유사도 계산
        
        Args:
            screen_img_path: 스크린샷 이미지 경로
            template_img_path: 비교할 템플릿 이미지 경로
            location: 비교할 위치 (x, y, w, h)
            
        Returns:
            유사도 (0.0 ~ 1.0), 오류 시 0.0
        """
        try:
            # 이미지 로드
            screen = read_image(screen_img_path, cv2.IMREAD_COLOR)
            template = self._read_template(template_img_path)
            
            if screen is None or template is None:
                return 0.0
            
            x, y, w, h = location
            
            # 화면에서 해당 영역 추출
            screen_region = screen[y:y+h, x:x+w]
            
            # 템플릿과 비교
            if screen_region.shape[:2] != template.shape[:2]:
                if template.shape[2] == 4:
                    return 0.0
                # 크기가 다르면 템플릿 매칭 사용
                result = self.match_template(screen, template)
                min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(result)
                return float(max_val)
            else:
                # 크기가 같으면 직접 비교
                result = self.match_template(screen_region, template)
                min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(result)
                return float(max_val)
            
        except Exception as e:
            logger.error(f"위치별 유사도 계산 중 오류: {e}")
            return 0.0
    
    def _non_max_suppression(self, boxes: List[Tuple[int, int, int, int]], 
                            overlap_thresh: float = 0.3) -> List[Tuple[int, int, int, int]]:
        """
        비최대 억제를 통해 겹치는 박스 제거
        
        Args:
            boxes: 박스 리스트 [(x, y, w, h), ...]
            overlap_thresh: 겹침 임계값
            
        Returns:
            필터링된 박스 리스트
        """
        if len(boxes) == 0:
            return []
        
        # 박스를 numpy 배열로 변환
        boxes_array = np.array(boxes)
        
        # 좌표 추출
        x1 = boxes_array[:, 0]
        y1 = boxes_array[:, 1]
        x2 = boxes_array[:, 0] + boxes_array[:, 2]
        y2 = boxes_array[:, 1] + boxes_array[:, 3]
        
        # 면적 계산
        areas = boxes_array[:, 2] * boxes_array[:, 3]
        
        # 정렬 (y 좌표 기준)
        idxs = np.argsort(y1)
        
        pick = []
        
        while len(idxs) > 0:
            last = len(idxs) - 1
            i = idxs[last]
            pick.append(i)
            
            # 겹치는 박스 찾기
            xx1 = np.maximum(x1[i], x1[idxs[:last]])
            yy1 = np.maximum(y1[i], y1[idxs[:last]])
            xx2 = np.minimum(x2[i], x2[idxs[:last]])
            yy2 = np.minimum(y2[i], y2[idxs[:last]])
            
            w = np.maximum(0, xx2 - xx1)
            h = np.maximum(0, yy2 - yy1)
            
            overlap = (w * h) / areas[idxs[:last]]
            
            # 겹침이 임계값 이하인 박스만 유지
            idxs = np.delete(idxs, np.concatenate(([last], 
                             np.where(overlap > overlap_thresh)[0])))
        
        return [boxes[i] for i in pick]
    
    def get_center(self, box: Tuple[int, int, int, int]) -> Tuple[int, int]:
        """
        박스의 중심 좌표 계산
        
        Args:
            box: (x, y, width, height)
            
        Returns:
            (center_x, center_y)
        """
        x, y, w, h = box
        return (x + w // 2, y + h // 2)
