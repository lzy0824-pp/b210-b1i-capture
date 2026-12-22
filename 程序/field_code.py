from pathlib import Path
import numpy as np
CODES=np.frombuffer(Path(__file__).with_name('b1i_codes.i8').read_bytes(),dtype='i1').reshape(63,2046)
def gen_code_B1I(prn):
    return CODES[prn-1]
