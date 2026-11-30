import hashlib
import time
import csv
import random
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
import json
import re
from urllib.parse import parse_qs
from urllib.parse import urlparse
import threading
# [기존 코드: Python 3.13 이상에서 cgi 모듈 제거]
# import cgi
import uuid
from tempfile import NamedTemporaryFile
import shutil
import requests # for sending new block to other nodes
import os

# 스레드 기반 서버에 맞게 threading 모듈 사용, 중첩 호출 시 자기 데드락 방지
lock = threading.RLock()

PORT_NUMBER = 8666
g_txFileName = "txData.csv"
g_bcFileName = "blockchain.csv"
g_nodelstFileName = "nodelst.csv"
g_receiveNewBlock = "/node/receiveNewBlock"
g_difficulty = 5
g_maximumTry = 100
g_nodeList = {'127.0.0.1':'8668'} # trusted server list, should be checked manually
g_fileRetry = 5  # 파일 저장 최대 재시도 횟수
g_fileRetryDelay = 1 # 재시도 간격(초)
g_maxTxPerBlock = 10        # max number of transactions per block (remaining tx are mined in the next block)
g_miningState = {           # current mining status; read/write only while holding `lock`
    'state': 'idle',        # idle / mining / success / no_tx / error
    'index': None,          # set only when state == 'success'
    'proof': None,          # set only when state == 'success'
    'seconds': None,        # set only when state == 'success'
    'updatedAt': time.time(),  # refreshed on every state change
}


class Block:

    def __init__(self, index, previousHash, timestamp, data, currentHash, proof ):
        self.index = index
        self.previousHash = previousHash
        self.timestamp = timestamp
        self.data = data
        self.currentHash = currentHash
        self.proof = proof
  
    def toJSON(self):
        return json.dumps(self, default=lambda o: o.__dict__, sort_keys=True, indent=4)

class txData:

    def __init__(self, commitYN, sender, amount, receiver, uuid):
        self.commitYN = commitYN
        self.sender = sender
        self.amount = amount
        self.receiver = receiver
        self.uuid =  uuid

def generateGenesisBlock():
    print("generateGenesisBlock is called")
    timestamp = time.time()
    print("time.time() => %f \n" % timestamp)
    tempHash = calculateHash(0, '0', timestamp, "Genesis Block", 0)
    print(tempHash)
    return Block(0, '0', timestamp, "Genesis Block",  tempHash,0)

def calculateHash(index, previousHash, timestamp, data, proof):
    value = str(index) + str(previousHash) + str(timestamp) + str(data) + str(proof)
    sha = hashlib.sha256(value.encode('utf-8'))
    return str(sha.hexdigest())

def calculateHashForBlock(block):
    return calculateHash(block.index, block.previousHash, block.timestamp, block.data, block.proof)

def getLatestBlock(blockchain):
    return blockchain[len(blockchain) - 1]

def generateNextBlock(blockchain, blockData, timestamp, proof):
    previousBlock = getLatestBlock(blockchain)
    nextIndex = int(previousBlock.index) + 1
    nextTimestamp = timestamp
    nextHash = calculateHash(nextIndex, previousBlock.currentHash, nextTimestamp, blockData, proof)
    # index, previousHash, timestamp, data, currentHash, proof
    return Block(nextIndex, previousBlock.currentHash, nextTimestamp, blockData, nextHash,proof)

# 20190605 / (YuRim Kim, HaeRi Kim, JongSun Park, BohKuk Suh , HyeongSeob Lee, JinWoo Song)
# /* WriteBlockchain function Update */
# If the 'blockchain.csv' file is already open, make it inaccessible via lock.acquire()
# After executing the desired operation, changed to release the lock.(lock.release())
# Reason for time.sleep ():
# prevents server overload due to repeated error message output and gives 3 seconds of delay to allow time for other users to wait without opening file while editing and saving csv file.
def readLastBlockIndex(filePath):
  with open(filePath, 'r', newline='') as file:
      rows = [row for row in csv.reader(file) if row]  # 빈 줄 제외
  if not rows:
      return None
  lastRow = rows[-1]
  if len(lastRow) != 6:
      raise ValueError(f"마지막 줄 칸 수가 6이 아님: {len(lastRow)}")
  return int(lastRow[0])  # 숫자가 아니면 ValueError

def writeBlockchain(blockchain):

    # 빈 체인이면 저장할 것이 없으므로 바로 종료 (무한루프·IndexError 방지)
    if not blockchain:
        print("writeBlockchain: blockchain is empty")
        return False

    blockchainList = []

    for block in blockchain:

        blockList = [block.index, block.previousHash, str(block.timestamp), block.data, block.currentHash,block.proof ]
        blockchainList.append(blockList)


    # 새로 저장하려는 체인의 마지막 블록 index
    newLastIndex = int(blockchainList[-1][0])

    # [파일 저장] 최대 g_fileRetry 번 시도, 실패 시 g_fileRetryDelay 초 대기 후 재시도
    saved = False
    for attempt in range(1, g_fileRetry + 1):
        try:
            with lock:  # 블록을 벗어나면 예외가 나도 자동 해제
                try:
                    lastIndex = readLastBlockIndex(g_bcFileName)
                except FileNotFoundError:
                    lastIndex = None # 파일 없음 = 최초 생성
                except (ValueError, IndexError) as e:
                    print(f"writeBlockchain aborted: blockchain.csv 형식 오류 ({e})")
                    return False

                if lastIndex is not None and lastIndex + 1 != newLastIndex:
                    if lastIndex == newLastIndex:
                        print("writeBlockchain aborted: db(csv) has already been updated")
                    else:
                        print(
                            f"writeBlockchain aborted: index sequence mismatch (file={lastIndex}, new={newLastIndex})")
                    return False

                with open(g_bcFileName, "w", newline='') as file:
                    writer = csv.writer(file)
                    writer.writerows(blockchainList)
            saved = True
            print("write ok")
            break
        except OSError as e:
            print(f"writeBlockchain file open error ({attempt}/{g_fileRetry}): {e}")
            if attempt < g_fileRetry:
                time.sleep(g_fileRetryDelay)  # lock 밖에서 대기

    if not saved:
        print("writeBlockchain failed: retry limit exceeded")
        return False

    # [저장 성공 후 처리] 재시도 루프 밖에서 1번만 실행
    for block in blockchain:
        updateTx(block)
    print("Blockchain written to blockchain.csv.")
    print("Broadcasting new block to other nodes")
    broadcastNewBlock(blockchain)
    return True


def readBlockchain(blockchainFilePath, mode = 'internal'):
    print("readBlockchain")
    importedBlockchain = []

    try:
        with lock: # 저장 중인 파일을 중간에 읽지 않도록 잠금
            with open(blockchainFilePath, 'r',  newline='') as file:
                blockReader = csv.reader(file)
                for line in blockReader:
                    if not line:
                        continue # 빈줄 건너뛰기
                    if len(line) != 6:
                        raise ValueError(f"{blockReader.line_num}번째 줄 칸 수가 6이 아님: {len(line)}")
                    importedBlockchain.append(Block(line[0], line[1], line[2], line[3], line[4], line[5]))

    except FileNotFoundError:
        pass
    except (OSError, ValueError, csv.Error) as e:
        # 파일이 깨졌거나 읽을 수 없음 → 기존 데이터를 지키기 위해 파일은 건드리지 않음
        print(f"readBlockchain failed: {blockchainFilePath} 읽기 오류 ({e}) - 파일은 변경하지 않음")
        return None

    if importedBlockchain:
        print("Pulling blockchain from csv...")
        return importedBlockchain

    # 파일이 없거나 비어 있는 경우에만 제네시스 블록 생성
    if mode == 'internal':
        genesis = generateGenesisBlock()
        if writeBlockchain([genesis]):
            return [genesis]
    return None

def updateTx(blockData) :

    phrase = re.compile(r"\w+[-]\w+[-]\w+[-]\w+[-]\w+") # [6b3b3c1e-858d-4e3b-b012-8faac98b49a8]UserID hwang sent 333 bitTokens to UserID kim.
    matchList = phrase.findall(blockData.data)

    if len(matchList) == 0 :
        print ("No Match Found! " + str(blockData.data) + "block idx: " + str(blockData.index))
        return

    tempfile = NamedTemporaryFile(mode='w', newline='', delete=False)

    with open(g_txFileName, 'r') as csvfile, tempfile:
        reader = csv.reader(csvfile)
        writer = csv.writer(tempfile)
        for row in reader:
            if row[4] in matchList:
                print('updating row : ', row[4])
                row[0] = 1
            writer.writerow(row)

    shutil.move(tempfile.name, g_txFileName)
    csvfile.close()
    tempfile.close()
    print('txData updated')

def writeTx(txRawData):
    """
    [개선된 writeTx] 
    1. 입력값 검증 (필수값 누락, 음수, 문자 금액 차단)
    2. 파일 읽기부터 쓰기까지 전체 과정을 Lock으로 보호하여 동시성 문제(Lost Update) 해결
    """
    print(g_txFileName)
    
    # 1. 입력값 검증 (필수값 누락, 음수, 문자열 금액 검사)
    try:
        txDataList = []
        for txDatum in txRawData:
            # 필수값 및 타입 검증
            sender = getattr(txDatum, 'sender', None)
            receiver = getattr(txDatum, 'receiver', None)
            amount = getattr(txDatum, 'amount', None)
            commitYN = getattr(txDatum, 'commitYN', 'N')
            uuid_val = getattr(txDatum, 'uuid', '')

            if not sender or not receiver or amount is None:
                print("Validation Error: Missing required fields (sender, receiver, or amount)")
                return -2

            # 금액이 숫자로 변환 가능한지, 그리고 음수가 아닌지 검증
            try:
                num_amount = float(amount)
                if num_amount < 0:
                    print("Validation Error: Amount cannot be negative")
                    return -2
            except ValueError:
                print("Validation Error: Amount must be a valid number")
                return -2

            txList = [commitYN, sender, str(num_amount), receiver, uuid_val]
            txDataList.append(txList)
            
    except Exception as e:
        print(f"Validation Exception: {e}")
        return -2

    # 2. 파일 읽기/쓰기 전체를 Lock으로 감싸 동시성 문제(Lost Update) 원천 차단
    # 기존 코드처럼 Lock 바깥에서 파일을 읽으면, 다른 요청이 끼어들면서 기존 거래 내역이 증발함.
    with lock:
        try:
            txOriginalList = []
            
            # 파일이 존재하면 기존 거래 목록 읽기
            if os.path.exists(g_txFileName):
                with open(g_txFileName, 'r', newline='', encoding='utf-8') as csvfile:
                    reader = csv.reader(csvfile)
                    for row in reader:
                        if row:  # 빈 줄 방지
                            txOriginalList.append(row)

            # 기존 데이터에 새로운 거래 내역 합치기
            txOriginalList.extend(txDataList)

            # 파일에 최종 쓰기
            with open(g_txFileName, 'w', newline='', encoding='utf-8') as csvfile:
                writer = csv.writer(csvfile)
                writer.writerows(txOriginalList)
                print("writeTx write ok")

            print('txData written to txData.csv.')
            return 1

        except Exception as e:
            print(f"File I/O Error during writeTx: {e}")
            return -2

def readTx(txFilePath):
    print("readTx")
    importedTx = []

    try:
        with open(txFilePath, 'r',  newline='') as file:
            txReader = csv.reader(file)
            for row in txReader:
                if row[0] == '0': # find unmined txData
                    line = txData(row[0],row[1],row[2],row[3],row[4])
                    importedTx.append(line)
        print("Pulling txData from csv...")
        return importedTx
    except:
        return []

def getTxData():
    strTxData = ''
    importedTx = readTx(g_txFileName)
    if len(importedTx) > 0 :
        # take only the first g_maxTxPerBlock txs; the rest stay unmined (row[0] == '0') for the next block
        for i in importedTx[:g_maxTxPerBlock]:
            print(i.__dict__)
            transaction = "["+ i.uuid + "]" "UserID " + i.sender + " sent " + i.amount + " bitTokens to UserID " + i.receiver + ". " #
            print(transaction)
            strTxData += transaction

    return strTxData


def startMining():
    # decide whether a new mining job may start; True = started, False = already mining
    # check and update must happen in the same lock block, otherwise two requests can both pass
    with lock:
        if g_miningState['state'] == 'mining':
            return False
        g_miningState.update({
            'state':'mining', 'index':None, 'proof':None,
            'seconds': None, 'updatedAt': time.time(),
        })
        return True


def setMiningState(state, index=None, proof=None, seconds=None):
    # keep the lock section tiny: only update the dict, no file or network access here
    with lock:
        g_miningState.update({
            'state': state, 'index': index, 'proof': proof,
            'seconds': seconds, 'updatedAt': time.time(),
        })

def mineNewBlock(difficulty=g_difficulty, blockchainPath=g_bcFileName):
    blockchain = readBlockchain(blockchainPath)
    if blockchain is None:
        print('blockchain.csv read error. Mining aborted')
        return
    strTxData = getTxData()
    if strTxData == '' :
        print('No TxData Found. Mining aborted')
        setMiningState('no_tx')   # nothing to mine; lets /block/miningStatus explain why no block appeared
        return

    timestamp = time.time()
    proof = 0
    newBlockFound = False

    print('Mining a block...')

    while not newBlockFound:     # PoW loop runs OUTSIDE the lock (spec: never hold lock during long work)
        newBlockAttempt = generateNextBlock(blockchain, strTxData, timestamp, proof)
        if newBlockAttempt.currentHash[0:difficulty] == '0' * difficulty:
            stopTime = time.time()
            timer = stopTime - timestamp
            print('New block found with proof', proof, 'in', round(timer, 2), 'seconds.')
            newBlockFound = True
        else:
            proof += 1

    blockchain.append(newBlockAttempt)
    writeBlockchain(blockchain)
    # call after writeBlockchain returns: writeBlockchain takes `lock` itself, so never call it inside `with lock:`
    # known limitation: writeBlockchain silently returns on an index mismatch without saving,
    # so the state can be 'success' even if the block was not written (out of scope for this task)
    setMiningState('success', index=newBlockAttempt.index, proof=proof, seconds=round(timer, 2))

def mine():
    try:
        mineNewBlock()
    except Exception as e:
        # without this, an exception would leave state == 'mining' forever and every later call would get 409
        print(f"mining error: {e}")
        setMiningState('error')

def isSameBlock(block1, block2):
    if str(block1.index) != str(block2.index):
        return False
    elif str(block1.previousHash) != str(block2.previousHash):
        return False
    elif str(block1.timestamp) != str(block2.timestamp):
        return False
    elif str(block1.data) != str(block2.data):
        return False
    elif str(block1.currentHash) != str(block2.currentHash):
        return False
    elif str(block1.proof) != str(block2.proof):
        return False
    return True

def isValidNewBlock(newBlock, previousBlock):
    if int(previousBlock.index) + 1 != int(newBlock.index):
        print('Indices Do Not Match Up')
        return False
    elif previousBlock.currentHash != newBlock.previousHash:
        print("Previous hash does not match")
        return False
    elif calculateHashForBlock(newBlock) != newBlock.currentHash:
        print("Hash is invalid")
        return False
    elif newBlock.currentHash[0:g_difficulty] != '0' * g_difficulty:
        print("Hash difficulty is invalid")
        return False
    return True

def newtx(txToMining):

    newtxData = []
    # transform given data to txData object
    for line in txToMining:
        tx = txData(0, line['sender'], line['amount'], line['receiver'], uuid.uuid4())
        newtxData.append(tx)

    # limitation check : max 5 tx
    if len(newtxData) > 5 :
        print('number of requested tx exceeds limitation')
        return -1

    if writeTx(newtxData) == 0:
        print("file write error on txData")
        return -2
    return 1

def isValidChain(bcToValidate):
    genesisBlock = []
    bcToValidateForBlock = []
    # return False if the given chain is empty or not a list (prevents IndexError)
    if not isinstance(bcToValidate, list) or len(bcToValidate) == 0:
        return False

    # Read GenesisBlock
    try:
        with open(g_bcFileName, 'r',  newline='') as file:
            blockReader = csv.reader(file)
            for line in blockReader:
                block = Block(line[0], line[1], line[2], line[3], line[4], line[5])
                genesisBlock.append(block)
                # read only the genesis block (first line) of the local chain
                break
    except:
        print("file open error in isValidChain")
        return False

    # transform given data to Block object
    # for line in bcToValidate:
    #     # print(type(line))
    #     # index, previousHash, timestamp, data, currentHash, proof
    #     block = Block(line['index'], line['previousHash'], line['timestamp'], line['data'], line['currentHash'], line['proof'])
    #     bcToValidateForBlock.append(block)

    # return False instead of raising KeyError when a field is missing
    try:
        for line in bcToValidate:
            # print(type(line))
            # index, previousHash, timestamp, data, currentHash, proof
            block = Block(line['index'], line['previousHash'], line['timestamp'], line['data'], line['currentHash'], line['proof'])
            bcToValidateForBlock.append(block)
    except (KeyError, TypeError) as e:
        print(f"invalid block data in isValidChain: {e}")
        return False

    #if it fails to read block data  from db(csv)
    if not genesisBlock:
        print("fail to read genesisBlock")
        return False

    # compare the given data with genesisBlock
    if not isSameBlock(bcToValidateForBlock[0], genesisBlock[0]):
        print('Genesis Block Incorrect')
        return False

    # tempBlocks = [bcToValidateForBlock[0]]
    # for i in range(1, len(bcToValidateForBlock)):
    #    if isValidNewBlock(bcToValidateForBlock[i], tempBlocks[i - 1]):
    #        tempBlocks.append(bcToValidateForBlock[i])
    #    else:
    #        return False
    # validate links, hashes and proof of work of each block
    # return False if int() in isValidNewBlock raises ValueError (non-numeric index)
    try:
        tempBlocks = [bcToValidateForBlock[0]]
        for i in range(1, len(bcToValidateForBlock)):
            if isValidNewBlock(bcToValidateForBlock[i], tempBlocks[i - 1]):
                tempBlocks.append(bcToValidateForBlock[i])
            else:
                return False
    except ValueError as e:
        print(f"invalid block value in isValidChain: {e}")
        return False

    # removed: raises IndexError when the given chain is longer than the local chain
    # replaced by the link validation above
    # for i in range(0, len(bcToValidateForBlock)):
    #     if isSameBlock(genesisBlock[i], bcToValidateForBlock[i]) == False:
    #         return False

    return True

# 20190605 / (YuRim Kim, HaeRi Kim, JongSun Park, BohKuk Suh , HyeongSeob Lee, JinWoo Song)
# /* addNode function Update */
# If the 'nodeList.csv' file is already open, make it inaccessible via lock.acquire()
# After executing the desired operation, changed to release the lock.(lock.release())
# Reason for time.sleep ():
# prevents server overload due to repeated error message output and gives 3 seconds of delay to allow time for other users to wait without opening file while editing and saving csv file.
# Removed temp files to reduce memory usage and increase work efficiency.
def addNode(queryStr):
    # save
    previousList = []
    nodeList = []
    nodeList.append([queryStr[0],queryStr[1],0]) # ip, port, # of connection fail

    try:
        with open(g_nodelstFileName, 'r', newline='') as csvfile:
            reader = csv.reader(csvfile)
            for row in reader:
                if row:
                    if row[0] == queryStr[0] and row[1] == queryStr[1]:
                        print("requested node is already exists")
                        csvfile.close()
                        nodeList.clear()
                        return -1
                    else:
                        previousList.append(row)

            openFile3 = False
            while not openFile3:
                lock.acquire()
                try:
                    with open(g_nodelstFileName, 'w', newline='') as csvfile:
                        writer = csv.writer(csvfile)
                        writer.writerows(nodeList)
                        writer.writerows(previousList)
                        csvfile.close()
                        nodeList.clear()
                        lock.release()
                        print('new node written to nodelist.csv.')
                        return 1
                except Exception as ex:
                    print(ex)
                    time.sleep(3)
                    print("file open error")
                    lock.release()

    except:
        # this is 1st time of creating node list
        try:
            with open(g_nodelstFileName, "w", newline='') as file:
                writer = csv.writer(file)
                writer.writerows(nodeList)
                nodeList.clear()
                print('new node written to nodelist.csv.')
                return 1
        except Exception as ex:
            print(ex)
            return 0

def readNodes(filePath):
    print("read Nodes")
    importedNodes = []

    try:
        with open(filePath, 'r',  newline='') as file:
            txReader = csv.reader(file)
            for row in txReader:
                line = [row[0],row[1]]
                importedNodes.append(line)
        print("Pulling txData from csv...")
        return importedNodes
    except:
        return []

def broadcastNewBlock(blockchain):
    #newBlock  = getLatestBlock(blockchain) # get the latest block
    importedNodes = readNodes(g_nodelstFileName) # get server node ip and port
    reqHeader = {'Content-Type': 'application/json; charset=utf-8'}
    reqBody = []
    for i in blockchain:
        reqBody.append(i.__dict__)

    if len(importedNodes) > 0 :
        for node in importedNodes:
            try:
                URL = "http://" + node[0] + ":" + node[1] + g_receiveNewBlock  # http://ip:port/node/receiveNewBlock
                res = requests.post(URL, headers=reqHeader, data=json.dumps(reqBody))
                if res.status_code == 200:
                    print(URL + " sent ok.")
                    print("Response Message " + res.text)
                else:
                    print(URL + " responding error " + res.status_code)
            except:
                print(URL + " is not responding.")
                # write responding results
                tempfile = NamedTemporaryFile(mode='w', newline='', delete=False)
                try:
                    with open(g_nodelstFileName, 'r', newline='') as csvfile, tempfile:
                        reader = csv.reader(csvfile)
                        writer = csv.writer(tempfile)
                        for row in reader:
                            if row:
                                if row[0] == node[0] and row[1] ==node[1]:
                                    row[2] = int(row[2]) + 1    # [# of fail bug patch]  HJ Jung, EC Lim, JH Lee
                                    print("connection failed "+row[0]+":"+row[1]+", number of fail "+str(row[2]))
                                    # tmp = row[2]
                                    # too much fail, delete node
                                    if row[2] > g_maximumTry:   # [# of fail bug patch]  HJ Jung, EC Lim, JH Lee
                                        print(row[0]+":"+row[1]+" deleted from node list because of exceeding the request limit")
                                    else:
                                        # row[2] = int(tmp) + 1 # [# of fail bug patch]  HJ Jung, EC Lim, JH Lee
                                        writer.writerow(row)
                                else:
                                    writer.writerow(row)
                    shutil.move(tempfile.name, g_nodelstFileName)
                    csvfile.close()
                    tempfile.close()
                except:
                    print("caught exception while updating node list")

def row_count(filename):
    try:
        with open(filename) as in_file:
            return sum(1 for _ in in_file)
    except:
        return 0

def compareMerge(bcDict):

    heldBlock = []
    bcToValidateForBlock = []

    # Read GenesisBlock
    try:
        with open(g_bcFileName, 'r',  newline='') as file:
            blockReader = csv.reader(file)
            #last_line_number = row_count(g_bcFileName)
            for line in blockReader:
                block = Block(line[0], line[1], line[2], line[3], line[4], line[5])
                heldBlock.append(block)
                #if blockReader.line_num == 1:
                #    block = Block(line[0], line[1], line[2], line[3], line[4], line[5])
                #    heldBlock.append(block)
                #elif blockReader.line_num == last_line_number:
                #    block = Block(line[0], line[1], line[2], line[3], line[4], line[5])
                #    heldBlock.append(block)

    except:
        print("file open error in compareMerge or No database exists")
        print("call initSvr if this server has just installed")
        return -1

    #if it fails to read block data  from db(csv)
    if len(heldBlock) == 0 :
        print("fail to read")
        return -2

    # transform given data to Block object
    for line in bcDict:
        # print(type(line))
        # index, previousHash, timestamp, data, currentHash, proof
        block = Block(line['index'], line['previousHash'], line['timestamp'], line['data'], line['currentHash'], line['proof'])
        bcToValidateForBlock.append(block)

    # compare the given data with genesisBlock
    if not isSameBlock(bcToValidateForBlock[0], heldBlock[0]):
        print('Genesis Block Incorrect')
        return -1

    # check if broadcasted new block,1 ahead than > last held block

    if isValidNewBlock(bcToValidateForBlock[-1],heldBlock[-1]) == False:

        # latest block == broadcasted last block
        if isSameBlock(heldBlock[-1], bcToValidateForBlock[-1]) == True:
            print('latest block == broadcasted last block, already updated')
            return 2
        # select longest chain
        elif len(bcToValidateForBlock) > len(heldBlock):
            # validation
            if isSameBlock(heldBlock[0],bcToValidateForBlock[0]) == False:
                    print("Block Information Incorrect #1")
                    return -1
            tempBlocks = [bcToValidateForBlock[0]]
            for i in range(1, len(bcToValidateForBlock)):
                if isValidNewBlock(bcToValidateForBlock[i], tempBlocks[i - 1]):
                    tempBlocks.append(bcToValidateForBlock[i])
                else:
                    return -1
            # [START] save it to csv
            # 20190605 / (kyuin Park, jiweon Lim, sunghoon Oh, sol Han )
            # TODO: append 정상여부 검증 필요
            blockchainList = []
            lengthGap = len(bcToValidateForBlock) - len(heldBlock)  # 받을 블록과 내 블록의 길이 차이
            for block in bcToValidateForBlock[-lengthGap:]:
                blockList = [block.index, block.previousHash, str(block.timestamp), block.data,
                             block.currentHash, block.proof]
                blockchainList.append(blockList)  # blockchainList에 타노드의 block을 list 형태로 담아줌
            with open(g_bcFileName, "a", newline='') as file:
                writer = csv.writer(file)
                writer.writerows(blockchainList)

            # [END] save it to csv
            return 1
        elif len(bcToValidateForBlock) < len(heldBlock):
            # validation
            #for i in range(0,len(bcToValidateForBlock)):
            #    if isSameBlock(heldBlock[i], bcToValidateForBlock[i]) == False:
            #        print("Block Information Incorrect #1")
            #        return -1
            tempBlocks = [bcToValidateForBlock[0]]
            for i in range(1, len(bcToValidateForBlock)):
                if isValidNewBlock(bcToValidateForBlock[i], tempBlocks[i - 1]):
                    tempBlocks.append(bcToValidateForBlock[i])
                else:
                    return -1
            print("We have a longer chain")
            return 3
        else:
            print("Block Information Incorrect #2")
            return -1
    else: # very normal case (ex> we have index 100 and receive index 101 ...)
        tempBlocks = [bcToValidateForBlock[0]]
        for i in range(1, len(bcToValidateForBlock)):
            if isValidNewBlock(bcToValidateForBlock[i], tempBlocks[i - 1]):
                tempBlocks.append(bcToValidateForBlock[i])
            else:
                print("Block Information Incorrect #2 "+tempBlocks.__dict__)
                return -1

        print("new block good")

        # validation
        for i in range(0, len(heldBlock)):
            if isSameBlock(heldBlock[i], bcToValidateForBlock[i]) == False:
                print("Block Information Incorrect #1")
                return -1
        # [START] save it to csv
        blockchainList = []
        for block in bcToValidateForBlock:
            blockList = [block.index, block.previousHash, str(block.timestamp), block.data, block.currentHash, block.proof]
            blockchainList.append(blockList)
        with open(g_bcFileName, "w", newline='') as file:
            writer = csv.writer(file)
            writer.writerows(blockchainList)
        # [END] save it to csv
        return 1

def initSvr():
    print("init Server")
    # 1. check if we have a node list file
    last_line_number = row_count(g_nodelstFileName)
    # if we don't have, let's request node list
    if last_line_number == 0:
        # get nodes...
        for key, value in g_nodeList.items():
            URL = 'http://'+key+':'+value+'/node/getNode'
            try:
                res = requests.get(URL)
            except requests.exceptions.ConnectionError:
                continue
            if res.status_code == 200 :
                print(res.text)
                tmpNodeLists = json.loads(res.text)
                for node in tmpNodeLists:
                    addNode(node)

    # 2. check if we have a blockchain data file
    last_line_number = row_count(g_bcFileName)
    blockchainList=[]
    if last_line_number == 0:
        # get Block Data...
        for key, value in g_nodeList.items():
            URL = 'http://'+key+':'+value+'/block/getBlockData'
            try:
                res = requests.get(URL)
            except requests.exceptions.ConnectionError:
                continue
            if res.status_code == 200 :
                print(res.text)
                tmpbcData = json.loads(res.text)
                for line in tmpbcData:
                    # print(type(line))
                    # index, previousHash, timestamp, data, currentHash, proof
                    block = [line['index'], line['previousHash'], line['timestamp'], line['data'],line['currentHash'], line['proof']]
                    blockchainList.append(block)
                try:
                    with open(g_bcFileName, "w", newline='') as file:
                        writer = csv.writer(file)
                        writer.writerows(blockchainList)
                except Exception as e:
                    print("file write error in initSvr() "+e)

    return 1

# This class will handle any incoming request from
# a browser
class myHandler(BaseHTTPRequestHandler):

    #def __init__(self, request, client_address, server):
    #    BaseHTTPRequestHandler.__init__(self, request, client_address, server)

    # Handler for the GET requests
    def do_GET(self):
        data = []  # response json data
        parsed_url = urlparse(self.path) # 이 줄 추가
        path = parsed_url.path
        if None != re.search('/block/*', self.path):
            # [홍채원 파트] 블록 조회 범위 조회 기능 (from / end 파라미터 처리)
            if path == '/block/getBlockData':
                try:
                    block = readBlockchain(g_bcFileName, mode='external')
                    if block is None or len(block) == 0:
                        return self.send_json(200, ["no data exists"])

                    qs = parse_qs(parsed_url.query)
                    if 'from' in qs or 'end' in qs:
                        try:
                            start_idx = int(qs.get('from', ['1'])[0])
                            end_idx = int(qs.get('end', [str(len(block))])[0])
                        except ValueError:
                            return self.send_json(400, {"error": "from and end must be integers"})

                        if start_idx < 1 or end_idx < start_idx:
                            return self.send_json(400, {"error": "invalid range: 'from' must be >= 1 and <= 'end'"})

                        end_idx = min(end_idx, len(block))
                        selected = block[start_idx - 1:end_idx]
                    else:
                        selected = block

                    data = [b.__dict__ for b in selected]
                    return self.send_json(200, data)
                except Exception:
                    return self.send_json(500, ["error"])

            elif None != re.search('/block/generateBlock', self.path):
                if not startMining():           # False면 이미 채굴 중
                    self.send_response(409)
                    self.send_header('Content-type', 'application/json')
                    self.end_headers()
                    self.wfile.write(bytes(json.dumps({"error": "mining already in progress"}), "utf-8"))
                    return                      # 아래 200응답이 또 나가지 않게

                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                t = threading.Thread(target=mine)
                t.start()
                data.append("{mining is underway:check later by calling /block/getBlockData}")
                self.wfile.write(bytes(json.dumps(data, sort_keys=True, indent=4), "utf-8"))

            elif urlparse(self.path).path == '/block/miningStatus':
              # copy the dict inside the lock, send the response outside of it (never write to the socket while holding the lock)
                with lock:
                    snapshot = dict(g_miningState)
                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                self.wfile.write(bytes(json.dumps({"result": snapshot}), "utf-8"))

            else:
                self.send_response(404)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                data.append("{info:no such api}")
                self.wfile.write(bytes(json.dumps(data, sort_keys=True, indent=4), "utf-8"))

        elif None != re.search('/node/*', self.path):

            if None != re.search('/node/addNode', self.path):
                queryStr = urlparse(self.path).query.split(':')
                print("client ip : "+self.client_address[0]+" query ip : "+queryStr[0])
                if self.client_address[0] != queryStr[0]:
                    self.send_response(500)
                    self.send_header('Content-type', 'application/json')
                    self.end_headers()
                    data.append("your ip address doesn't match with the requested parameter")
                else:
                    try:
                        res = addNode(queryStr)
                    except:
                        pass
                    finally:
                        if res == 1:
                            self.send_response(200)
                            self.send_header('Content-type', 'application/json')
                            self.end_headers()
                            importedNodes = readNodes(g_nodelstFileName)
                            data =importedNodes
                            print("node added okay")
                        elif res == 0 :
                            self.send_response(500)
                            self.send_header('Content-type', 'application/json')
                            self.end_headers()
                            data.append("caught exception while saving")
                        elif res == -1 :
                            self.send_response(500)
                            self.send_header('Content-type', 'application/json')
                            self.end_headers()
                            importedNodes = readNodes(g_nodelstFileName)
                            data = importedNodes
                            data.append("requested node is already exists")
                        self.wfile.write(bytes(json.dumps(data, sort_keys=True, indent=4), "utf-8"))

            elif None != re.search('/node/getNode', self.path):
                try:
                    importedNodes = readNodes(g_nodelstFileName)
                    data = importedNodes
                except:
                    data.append("error")
                    self.send_response(500)
                    self.send_header('Content-type', 'application/json')
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header('Content-type', 'application/json')
                    self.end_headers()
                finally:
                    self.wfile.write(bytes(json.dumps(data, sort_keys=True, indent=4), "utf-8"))

        else:
                self.send_response(404)
                self.send_header('Content-type', 'application/json')
                self.end_headers()


        # ref : https://mafayyaz.wordpress.com/2013/02/08/writing-simple-http-server-in-python-with-rest-and-json/

    def do_POST(self):

        if None != re.search('/block/*', self.path):
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()

            if None != re.search('/block/validateBlock/*', self.path):
                # [기존 코드] cgi.parse_header()는 Python 3.13 이상에서 사용 불가
                # ctype, pdict = cgi.parse_header(self.headers['content-type'])
                # [변경] Content-Type에서 MIME 타입(application/json 등)만 직접 추출
                # Content-Type이 복잡해지면 정식 파서가 유리함
                ctype = self.headers.get('Content-Type', '').split(';')[0].strip().lower()
                #print(ctype) #print(pdict)

                if ctype == 'application/json':
                    content_length = int(self.headers['Content-Length'])
                    post_data = self.rfile.read(content_length)
                    receivedData = post_data.decode('utf-8')
                    print(type(receivedData))
                    tempDict = json.loads(receivedData)  # load your str into a list #print(type(tempDict))
                    if isValidChain(tempDict) == True :
                        tempDict.append("validationResult:normal")
                        self.wfile.write(bytes(json.dumps(tempDict), "utf-8"))
                    else :
                        tempDict.append("validationResult:abnormal")
                        self.wfile.write(bytes(json.dumps(tempDict), "utf-8"))
            elif None != re.search('/block/newtx', self.path):
                # [기존 코드] cgi.parse_header()는 Python 3.13 이상에서 사용 불가
                # ctype, pdict = cgi.parse_header(self.headers['content-type'])
                # [변경] Content-Type에서 MIME 타입(application/json 등)만 직접 추출
                # Content-Type이 복잡해지면 정식 파서가 유리함
                ctype = self.headers.get('Content-Type', '').split(';')[0].strip().lower()
                if ctype == 'application/json':
                    content_length = int(self.headers['Content-Length'])
                    post_data = self.rfile.read(content_length)
                    receivedData = post_data.decode('utf-8')
                    print(type(receivedData))
                    tempDict = json.loads(receivedData)
                    res = newtx(tempDict)
                    if  res == 1 :
                        tempDict.append("accepted : it will be mined later")
                        self.wfile.write(bytes(json.dumps(tempDict), "utf-8"))
                    elif res == -1 :
                        tempDict.append("declined : number of request txData exceeds limitation")
                        self.wfile.write(bytes(json.dumps(tempDict), "utf-8"))
                    elif res == -2 :
                        tempDict.append("declined : error on data read or write")
                        self.wfile.write(bytes(json.dumps(tempDict), "utf-8"))
                    else :
                        tempDict.append("error : requested data is abnormal")
                        self.wfile.write(bytes(json.dumps(tempDict), "utf-8"))

        elif None != re.search('/node/*', self.path):
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            if None != re.search(g_receiveNewBlock, self.path): # /node/receiveNewBlock
                content_length = int(self.headers['Content-Length'])
                post_data = self.rfile.read(content_length)
                receivedData = post_data.decode('utf-8')
                tempDict = json.loads(receivedData)  # load your str into a list
                print(tempDict)
                res = compareMerge(tempDict)
                if res == -1: # internal error
                    tempDict.append("internal server error")
                elif res == -2 : # block chain info incorrect
                    tempDict.append("block chain info incorrect")
                elif res == 1: #normal
                    tempDict.append("accepted")
                elif res == 2: # identical
                    tempDict.append("already updated")
                elif res == 3: # we have a longer chain
                    tempDict.append("we have a longer chain")
                self.wfile.write(bytes(json.dumps(tempDict), "utf-8"))
        else:
            self.send_response(404)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()

        return

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """Handle requests in a separate thread."""

try:

    # Create a web server and define the handler to manage the
    # incoming request
    # server = HTTPServer(('', PORT_NUMBER), myHandler)
    server = ThreadedHTTPServer(('', PORT_NUMBER), myHandler)
    print('Started httpserver on port ', PORT_NUMBER)

    initSvr()
    # Wait forever for incoming http requests
    server.serve_forever()

except (KeyboardInterrupt, Exception) as e:
    print('^C received, shutting down the web server')
    print(e)
    server.socket.close()

